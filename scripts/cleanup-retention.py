#!/usr/bin/env python3
"""Prune wuzhu-dispatch historical records older than the retention window.

The dispatcher keeps operational state (users, tokens, registered nodes, current
node status, tasks, and artifact references). This job only prunes time-series
and log tables so the control plane remains usable while history is bounded.
"""
from __future__ import annotations

import argparse
import os
from datetime import datetime, timedelta

from db_regional import connect as regional_connect

# Table/column names are fixed constants, never user input.
RETENTION_TABLES = (
    ("node_metrics_history", "recorded_at"),
    ("task_logs", "log_time"),
    ("audit_logs", "created_at"),
)
TERMINAL_TASK_STATUSES = ("success", "failed", "cancelled", "timeout")


def db_connect():
    """Connect through the regional selector (HK first, SVRSt standby)."""
    return regional_connect()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--days", type=int, default=int(os.environ.get("DISPATCH_RETENTION_DAYS", "30")))
    args = parser.parse_args()
    if args.days < 1:
        raise SystemExit("retention days must be >= 1")

    # The application stores UTC timestamps with datetime.utcnow().
    cutoff = datetime.utcnow() - timedelta(days=args.days)
    conn = db_connect()
    deleted_total = 0
    try:
        with conn.cursor() as cur:
            results = []
            for table, column in RETENTION_TABLES:
                cur.execute(
                    f"SELECT COUNT(*) FROM `{table}` WHERE `{column}` < %s",
                    (cutoff,),
                )
                count_row = cur.fetchone()
                candidate_count = int(count_row[0]) if count_row else 0
                deleted = 0
                if not args.dry_run and candidate_count:
                    cur.execute(
                        f"DELETE FROM `{table}` WHERE `{column}` < %s",
                        (cutoff,),
                    )
                    deleted = cur.rowcount
                    deleted_total += deleted
                results.append((table, candidate_count, deleted))

            # Expired browser sessions are disposable regardless of the history
            # window and should not accumulate indefinitely.
            cur.execute("SELECT COUNT(*) FROM `sessions` WHERE `expires_at` < UTC_TIMESTAMP()")
            sessions_row = cur.fetchone()
            expired_sessions = int(sessions_row[0]) if sessions_row else 0
            deleted_sessions = 0
            if not args.dry_run and expired_sessions:
                cur.execute("DELETE FROM `sessions` WHERE `expires_at` < UTC_TIMESTAMP()")
                deleted_sessions = cur.rowcount
                deleted_total += deleted_sessions

            task_placeholders = ",".join(["%s"] * len(TERMINAL_TASK_STATUSES))
            cur.execute(
                f"SELECT COUNT(*) FROM `tasks` "
                f"WHERE `created_at` < %s AND `status` IN ({task_placeholders})",
                (cutoff, *TERMINAL_TASK_STATUSES),
            )
            task_row = cur.fetchone()
            old_terminal_tasks = int(task_row[0]) if task_row else 0
            deleted_tasks = 0
            if not args.dry_run and old_terminal_tasks:
                cur.execute(
                    f"DELETE FROM `tasks` "
                    f"WHERE `created_at` < %s AND `status` IN ({task_placeholders})",
                    (cutoff, *TERMINAL_TASK_STATUSES),
                )
                deleted_tasks = cur.rowcount
                deleted_total += deleted_tasks

        if args.dry_run:
            conn.rollback()
        else:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    mode = "DRY-RUN" if args.dry_run else "APPLIED"
    print(f"mode={mode} cutoff={cutoff.isoformat(timespec='seconds')} retention_days={args.days}")
    for table, candidate_count, deleted in results:
        print(f"{table}: candidates={candidate_count} deleted={deleted}")
    print(f"sessions: expired={expired_sessions} deleted={deleted_sessions}")
    print(f"tasks: old_terminal={old_terminal_tasks} deleted={deleted_tasks}")
    print(f"deleted_total={deleted_total}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
