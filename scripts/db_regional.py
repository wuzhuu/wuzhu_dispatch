"""Regional HK/SVRSt selection for the retention job's native pymysql connection.

pymysql is kept as the driver (no SQL-manager objects). Only the host choice and
the per-session auto-increment parity are handled here:

  * REGION=hk → HK first, SVRSt as standby; REGION=us reverses the order.
  * A connection is pinned to one endpoint for its whole transaction and gets
    SESSION auto_increment_increment=2 with the physical offset (HK 1, US 2).
  * Only transport failures fall through to the standby. Any SQL error is
    raised so a possibly-committed transaction is never replayed elsewhere.
"""
from __future__ import annotations

import logging
import os
import time

import pymysql

logger = logging.getLogger(__name__)

HK_HOSTS = frozenset({"223.254.145.145", "mysql.31411414.xyz"})
US_HOSTS = frozenset({"100.107.56.36", "svrst.taila1c299.ts.net"})
PHYSICAL_OFFSET = {"hk": 1, "us": 2}
CONNECTIVITY_ERRORS = {2002, 2003, 2006, 2013, 2055}


def endpoint_of(host: str) -> str:
    host = (host or "").strip().rstrip(".")
    if host in HK_HOSTS or host.split(".")[0] in {h.split(".")[0] for h in HK_HOSTS}:
        return "hk"
    if host in US_HOSTS or host.split(".")[0] in {h.split(".")[0] for h in US_HOSTS}:
        return "us"
    raise ValueError(f"Unknown physical database endpoint: {host!r}")


def endpoint_order(region: str) -> tuple[str, ...]:
    return ("us", "hk") if region.strip().lower() == "us" else ("hk", "us")


class EndpointHealth:
    def __init__(self, cooldown: int = 30):
        self.cooldown = cooldown
        self._down: dict[str, float] = {}

    def order(self, region: str) -> tuple[str, ...]:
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
    for endpoint in health.order(settings["region"]):
        host = settings["hosts"].get(endpoint)
        if not host:
            continue
        try:
            conn = pymysql.connect(
                host=host,
                port=settings["ports"].get(endpoint, settings["port"]),
                user=settings["user"],
                password=settings["password"],
                database=settings["database"],
                charset="utf8mb4",
                autocommit=False,
                connect_timeout=10,
                read_timeout=30,
                write_timeout=30,
            )
        except pymysql.err.OperationalError as exc:
            code = exc.args[0] if exc.args else None
            if code not in CONNECTIVITY_ERRORS:
                raise
            health.observe(endpoint, False)
            last_error = exc
            logger.warning("MySQL endpoint %s unreachable (%s), trying standby", endpoint, code)
            continue
        health.observe(endpoint, True)
        with conn.cursor() as cur:
            cur.execute(
                "SET SESSION auto_increment_increment=2, auto_increment_offset=%d"
                % PHYSICAL_OFFSET[endpoint]
            )
        conn.commit()
        return conn
    raise last_error or RuntimeError("No reachable MySQL endpoint")


def _settings() -> dict:
    region = os.environ.get("REGION") or os.environ.get("MYSQL_REGION") or "hk"
    primary = os.environ.get("MYSQL_HOST", "localhost")
    standby = (os.environ.get("MYSQL_SECONDARY_HOST") or "").strip()
    hosts: dict[str, str] = {}
    ports: dict[str, int] = {}
    port = int(os.environ.get("MYSQL_PORT", "3306"))
    try:
        hosts[endpoint_of(primary)] = primary
        ports[endpoint_of(primary)] = port
    except ValueError:
        logger.warning("MYSQL_HOST is not a known physical endpoint; regional mode off")
        return {"region": region, "hosts": {}, "ports": {}, "port": port,
                "user": os.environ.get("MYSQL_USER", "root"),
                "password": os.environ.get("MYSQL_PASSWORD", ""),
                "database": os.environ.get("MYSQL_DATABASE", "wuzhu_dispatch")}
    if standby:
        try:
            hosts[endpoint_of(standby)] = standby
            ports[endpoint_of(standby)] = int(os.environ.get("MYSQL_SECONDARY_PORT", str(port)))
        except ValueError:
            logger.warning("MYSQL_SECONDARY_HOST is not a known physical endpoint; no failover")
    return {
        "region": region,
        "hosts": hosts,
        "ports": ports,
        "port": port,
        "user": os.environ.get("MYSQL_USER", "root"),
        "password": os.environ.get("MYSQL_PASSWORD", ""),
        "database": os.environ.get("MYSQL_DATABASE", "wuzhu_dispatch"),
    }
