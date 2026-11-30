#!/usr/bin/env python3
"""Run a wuzhu-dispatch side script with the service's own registry environment.

The dispatcher's systemd unit injects the signed directory settings plus a
credential file. Side scripts (retention cleanup, self-tests) need the same
context but are not run by systemd, so this wrapper assembles it from the
published service env + the operator credential snapshot instead of asking the
script to carry credentials.

Usage: dispatch_run.py <script.py> [args...]
"""
import os
import runpy
import sys

SERVICE_ENV = '/etc/sql-manager/services/wuzhu-dispatcher.service.env'
FALLBACK_ENV = os.path.expanduser('~/.config/sql-manager/runtime.env')
FALLBACK_CRED = os.path.expanduser('~/.config/sql-manager/credential.json')


def load_env(path):
    loaded = {}
    if not os.path.exists(path):
        return loaded
    for line in open(path):
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        loaded[k.strip()] = v.strip().strip('"').strip("'")
    return loaded


def main():
    if len(sys.argv) < 2:
        raise SystemExit('usage: dispatch_run.py <script.py> [args...]')

    env = load_env(SERVICE_ENV) or load_env(FALLBACK_ENV)
    for k, v in env.items():
        os.environ.setdefault(k, v)

    if not os.getenv('SQL_MANAGER_CREDENTIAL_FILE'):
        if os.path.exists(FALLBACK_CRED):
            os.environ['SQL_MANAGER_CREDENTIAL_FILE'] = FALLBACK_CRED
        else:
            raise SystemExit('no SQL-manager credential available')

    # Operator snapshot lives in the hermes home; systemd would have used
    # LoadCredential= with a 0400 root-owned copy.
    script = sys.argv[1]
    sys.argv = sys.argv[1:]
    sys.path.insert(0, os.path.dirname(os.path.abspath(script)))
    runpy.run_path(script, run_name='__main__')


if __name__ == '__main__':
    main()