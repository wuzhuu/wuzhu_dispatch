"""Retired regional database selector.

Dispatcher database access is implemented only in ``app.database`` through the
signed SQL-manager 0.5.8 service directory. Importing this legacy module fails
closed so no caller can reintroduce fixed hosts, standby ordering, or fallback.
"""
from __future__ import annotations


def __getattr__(name: str):
    raise RuntimeError(
        "app.db_regional is retired; use app.database and connect_service routing"
    )
