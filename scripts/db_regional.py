"""Endpoint selection for wuzhu-dispatch side scripts (retention job etc.).

Now a thin compatibility shim over the signed SQL-manager directory, matching
``dispatcher/app/database.py``. It keeps the legacy ``connect()`` contract used
by ``cleanup-retention.py`` but no longer carries its own host list, its own
credential handling, or its own auto-increment bookkeeping:

  * physical host selection, group-membership admission and per-session
    ``auto_increment_increment``/``offset`` parity come from
    ``sql_manager_client.connect_service`` (same code path as production);
  * credentials come from the systemd credential file
    (``$SQL_MANAGER_CREDENTIAL_FILE`` / ``$CREDENTIALS_DIRECTORY``), never from
    ``MYSQL_USER``/``MYSQL_PASSWORD`` environment variables, which were always
    empty here and made the job fail with ``Access denied for user 'root'``.

Historical note: this file used to read ``/opt/db-endpoints`` (removed with the
old architecture) and fall back to a hardcoded HK/US host pair with a bogus
increment of 2, which is no longer the cluster's allocation.
"""
from __future__ import annotations

import os
import sys

from pymysql.cursors import DictCursor

# Fail loudly rather than silently importing some other copy.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sql_manager_client import connect_service  # noqa: E402

DEFAULT_DATABASE = os.environ.get("PROJECT_MANAGER_DB_NAME", "wuzhu_dispatch")


def connect(database: str | None = None, **options):
    """Open a routed PyMySQL connection.

    Positional cursors are kept (the retention job indexes ``row[0]``); pass
    ``dict_cursor=True`` for callers that want mappings.
    """
    dict_cursor = options.pop("dict_cursor", False)
    database = database or os.environ.get("DISPATCH_DB_NAME", DEFAULT_DATABASE)
    options.setdefault("charset", "utf8mb4")
    options.setdefault("autocommit", False)
    conn = connect_service(database, driver="pymysql", **options)
    if dict_cursor:
        conn.cursorclass = DictCursor
    return conn


def describe() -> dict:
    """Read-only introspection used by health/self-test paths."""
    from sql_manager_client import deployment

    database, zone = deployment._settings(DEFAULT_DATABASE)
    return {"database": database, "session_zone": zone,
            "routing_mode": os.getenv("SQL_MANAGER_ROUTING_MODE", "legacy")}