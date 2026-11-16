# Regional MySQL connections

The dispatcher and retention job keep their native SQLAlchemy/asyncmy and PyMySQL drivers. `MYSQL_REGION=hk` prefers Hong Kong and uses SVRSt after connection transport failures. `MYSQL_REGION=us` reverses the preference. Configure both host/port pairs in the existing protected runtime environment; do not commit credentials.

Every newly established connection sets increment 2, physical offset HK 1 / US 2, and timezone +08:00. Unknown physical hosts are rejected. Existing IDs are unchanged. Engine pools use pre-ping and recycling; standby connections use NullPool. SQLAlchemy wrappers are unwrapped to inspect actual driver error numbers; permission errors never trigger failover. No business transaction is replayed after an uncertain result. Sessions are returned without an active transaction; startup migrations use the first reachable session.

An explicit DATABASE_URL selects the existing single-endpoint mode (including isolated tests); it disables regional host selection. Keep production cluster configuration in the MYSQL_* fields so physical session parity is enforced.

Run `python scripts/test_regional_adapters.py` with the dispatcher interpreter. The tests use dummy settings and fake connections. Retention remains configured by its systemd EnvironmentFile, and SQL-manager's independent synchronizer owns replication and the existing bounded D1 snapshots/recovery. These native drivers do not claim D1 SQL compatibility.

The separate dashboard source is maintained in the private project-manager repository. Runtime dashboard credentials and its source are excluded from this public repository.
