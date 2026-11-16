"""Regional dual-endpoint selection for the wuzhu_dispatch native MySQL driver.

The dispatcher keeps using SQLAlchemy + asyncmy (no SQL-manager client objects are
injected into the async engine). This module only decides *which* physical MySQL
host a connection may use, never how a transaction is executed:

  * region "hk" (wuzhuCloud): HK first, US (SVRSt) as standby. "us" reverses it.
  * Every new session is pinned to one endpoint for its whole transaction and
    gets `auto_increment_increment=2` plus the endpoint's physical parity
    (HK odd = 1, US even = 2), so both writers can coexist on one logical table.
  * Only transport-level connection failures trigger a switch to the other
    endpoint. SQL/transaction errors are never retried on another host, because
    an unknown commit must not be replayed.

Endpoints are named, never credential-bearing; credentials keep coming from the
existing environment (MYSQL_USER / MYSQL_PASSWORD).
"""
from __future__ import annotations

import logging
import errno
import socket
import threading
import time

logger = logging.getLogger(__name__)

# Endpoint identity is fixed: HK is the historical primary, US/SVRSt the standby.
HK_HOSTS = frozenset({"223.254.145.145", "mysql.31411414.xyz"})
US_HOSTS = frozenset({"100.107.56.36", "svrst.taila1c299.ts.net"})

# Physical parity of each endpoint. HK must emit odd ids, SVRSt even ids.
PHYSICAL_OFFSET = {"hk": 1, "us": 2}
AUTO_INCREMENT_INCREMENT = 2


class UnknownEndpoint(ValueError):
    """The configured host is neither the HK nor the US physical endpoint."""


def endpoint_of(host: str) -> str:
    host = (host or "").strip().rstrip(".").lower()
    if host in HK_HOSTS:
        return "hk"
    if host in US_HOSTS:
        return "us"
    raise UnknownEndpoint(f"Unknown physical database endpoint: {host!r}")


def endpoint_order(region: str | None) -> tuple[str, ...]:
    return ("us", "hk") if (region or "hk").strip().lower() == "us" else ("hk", "us")


def host_for(endpoint: str, known: dict[str, str]) -> str:
    return known[endpoint]


def session_init_command(endpoint: str) -> str:
    """SESSION-level parity guard; never changes GLOBAL server variables."""
    if endpoint not in PHYSICAL_OFFSET:
        raise UnknownEndpoint(endpoint)
    return (
        "SET SESSION auto_increment_increment=%d, auto_increment_offset=%d, time_zone='+08:00'"
        % (AUTO_INCREMENT_INCREMENT, PHYSICAL_OFFSET[endpoint])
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
        if code is None and args and isinstance(args[0], int): code = args[0]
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

    def order(self, region: str | None) -> tuple[str, ...]:
        preferred = endpoint_order(region)
        alive = tuple(e for e in preferred if self.available(e))
        return alive or preferred


health = EndpointHealth()
