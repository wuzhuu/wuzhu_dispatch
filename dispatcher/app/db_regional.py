"""Endpoint selection for the wuzhu_dispatch native MySQL driver.

The dispatcher keeps using SQLAlchemy + asyncmy (no SQL-manager client objects
are injected into the async engine). This module only decides *which* physical
MySQL host a connection may use, never how a transaction is executed:

  * **Order comes from the directory**: ``proxies.db_endpoints`` ordered by
    ``priority``, published to ``/var/lib/db-endpoints/endpoints.json`` and read
    through ``/opt/db-endpoints/db_endpoints.py``. Editing one row now reorders
    every consumer instead of editing host sets in every service.
  * Every new session is pinned to one endpoint for its whole transaction and
    gets ``auto_increment_increment`` = number of active peers, plus that
    endpoint's caller-independent identity offset. Offsets never depend on who
    is asking, so two hosts cannot hand the same offset to different databases.
  * Only transport-level connection failures trigger a switch to the next
    endpoint. SQL/transaction errors are never retried on another host, because
    an unknown commit must not be replayed.

``MYSQL_REGION`` survives only as a *fallback hint* for the case where the
directory has never been written; when the directory is readable its priority
is authoritative, which is what "选库由库里的字段决定" means.

Endpoints are named, never credential-bearing; credentials keep coming from the
existing environment (MYSQL_USER / MYSQL_PASSWORD).
"""
from __future__ import annotations

import logging
import errno
import os
import socket
import sys
import threading
import time

logger = logging.getLogger(__name__)

DIRECTORY_PATH = os.environ.get("DB_ENDPOINTS_PATH", "/opt/db-endpoints")

# Used only while the directory has never been written. Mirrors the live table
# so a cold start cannot dial the retired 223.254.145.145 instance.
BOOTSTRAP = (
    {"name": "wuzhucloud-hk", "host": "100.105.186.31", "port": 3306, "priority": 10, "id": 1},
    {"name": "svrst", "host": "100.107.56.36", "port": 3306, "priority": 20, "id": 3},
)


class UnknownEndpoint(ValueError):
    """The configured host is not a directory endpoint."""


def _directory():
    if DIRECTORY_PATH not in sys.path:
        sys.path.insert(0, DIRECTORY_PATH)
    try:
        import db_endpoints  # noqa: PLC0415 - optional dependency by design
        return db_endpoints
    except Exception as exc:  # noqa: BLE001 - degrade, never break the API
        logger.warning("endpoint directory unavailable (%s); using bootstrap order",
                       type(exc).__name__)
        return None


_DIRECTORY = _directory()


def endpoints() -> list[dict]:
    """Endpoints in the order *this host* should try them (nearest first).

    ``offset`` is the endpoint's caller-independent identity rank, not its
    position here — otherwise two hosts would hand the same offset to different
    databases and their ids would collide.
    """
    if not _DIRECTORY:
        return [{"name": row["name"], "host": row["host"], "port": int(row["port"]),
                 "priority": row["priority"], "offset": rank + 1,
                 "distance_km": None, "local": False}
                for rank, row in enumerate(BOOTSTRAP)]
    return [{"name": row["name"], "host": row["host"], "port": int(row["port"]),
             "priority": row["priority"], "offset": _DIRECTORY.offset_for(row["host"]),
             "distance_km": row.get("distance_km"), "local": bool(row.get("local"))}
            for row in _DIRECTORY.ordered()]


def increment() -> int:
    """``auto_increment_increment`` — one slot per active peer."""
    return _DIRECTORY.increment() if _DIRECTORY else len(BOOTSTRAP)


def endpoint_of(host: str) -> str:
    """Directory name of a configured host. Raises for unknown physical hosts."""
    probe = (_DIRECTORY.canonical_host(host) if _DIRECTORY
             else (host or "").strip().rstrip(".").lower())
    for row in endpoints():
        if row["host"] == probe:
            return row["name"]
    raise UnknownEndpoint(f"Unknown physical database endpoint: {host!r}")


def endpoint_order(region: str | None = None) -> tuple[str, ...]:
    """Endpoints in the order they must be tried.

    The directory priority is authoritative. ``region`` only reorders the
    built-in bootstrap list, i.e. before the first successful refresh.
    """
    rows = endpoints()
    if _DIRECTORY is None and (region or "hk").strip().lower() == "us":
        return tuple(row["name"] for row in reversed(rows))
    return tuple(row["name"] for row in rows)


def host_for(endpoint: str, known: dict[str, str]) -> str:
    return known[endpoint]


def offset_for(endpoint: str) -> int:
    for row in endpoints():
        if row["name"] == endpoint:
            return row["offset"]
    raise UnknownEndpoint(endpoint)


def session_init_command(endpoint: str) -> str:
    """SESSION-level parity guard; never changes GLOBAL server variables.

    The increment is the number of active peers, so adding a third equal
    database does not require editing this file.
    """
    return (
        "SET SESSION auto_increment_increment=%d, auto_increment_offset=%d, time_zone='+08:00'"
        % (increment(), offset_for(endpoint))
    )


def _connectivity_error(exc: BaseException) -> bool:
    """Mirror the SQL-manager client's conservative transport-error rule."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (ConnectionError, TimeoutError, socket.gaierror)):
            return True
        if isinstance(exc, OSError) and exc.errno in {
                errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNREFUSED,
                errno.ECONNRESET, errno.ETIMEDOUT, errno.EPIPE}:
            return True
        args = getattr(exc, 'args', ())
        code = getattr(exc, 'errno', None)
        if code is None and args and isinstance(args[0], int):
            code = args[0]
        if code is not None:
            return code in {2002, 2003, 2005, 2006, 2013, 2055}
        exc = getattr(exc, 'orig', None) or exc.__cause__ or exc.__context__
    return False


class EndpointHealth:
    """Short, process-local cooldown so a dead endpoint is not dialled per request."""

    def __init__(self, cooldown_seconds: int = 30):
        self.cooldown_seconds = cooldown_seconds
        self._down_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def available(self, endpoint: str) -> bool:
        with self._lock:
            return self._down_until.get(endpoint, 0.0) <= time.monotonic()

    def observe(self, endpoint: str, healthy: bool) -> None:
        with self._lock:
            if healthy:
                self._down_until.pop(endpoint, None)
            else:
                self._down_until[endpoint] = time.monotonic() + self.cooldown_seconds

    def order(self, region: str | None = None) -> tuple[str, ...]:
        preferred = endpoint_order(region)
        alive = tuple(e for e in preferred if self.available(e))
        return alive or preferred


health = EndpointHealth()


def describe() -> dict:
    """Diagnostics for health checks: the order in force and where it came from."""
    return {
        "order": [(row["name"], row["host"], row["port"], row["offset"]) for row in endpoints()],
        "source": (_DIRECTORY.source() if _DIRECTORY else "bootstrap (directory not importable)"),
        "stale": bool(_DIRECTORY.stale()) if _DIRECTORY else True,
    }
