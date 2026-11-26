"""Contract tests for directory-driven regional selection in wuzhu_dispatch.

The endpoint names are now the ``db_endpoints.name`` values (wuzhucloud-hk,
svrst) instead of the old hk/us shortcuts, and the order comes from
``priority`` rather than ``MYSQL_REGION``. What must NOT change is the safety
rule: only transport errors may ever move a connection to another endpoint.
"""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest

from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool
import pymysql

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def database(dsn=''):
    pkg = types.ModuleType('regional_test_app')
    pkg.__path__ = [str(ROOT / 'dispatcher/app')]
    sys.modules[pkg.__name__] = pkg
    config = types.ModuleType(pkg.__name__ + '.config')
    config.settings = types.SimpleNamespace(
        database_url=dsn, mysql_user='test', mysql_password='test',
        mysql_host='100.105.186.31', mysql_secondary_host='100.107.56.36',
        mysql_port=3306, mysql_secondary_port=3306, mysql_database='test',
        mysql_region='hk')
    sys.modules[config.__name__] = config
    regional = load(pkg.__name__ + '.db_regional', ROOT / 'dispatcher/app/db_regional.py')
    module = load(pkg.__name__ + '.database', ROOT / 'dispatcher/app/database.py')
    return module, regional


def wrapped(code):
    return OperationalError(None, None, pymysql.err.OperationalError(code, 'probe'))


class DirectoryTests(unittest.TestCase):
    def test_order_is_priority_order_from_directory(self):
        _, r = database()
        rows = r.endpoints()
        self.assertEqual([row['name'] for row in rows], ['wuzhucloud-hk', 'svrst'])
        self.assertEqual([row['host'] for row in rows], ['100.105.186.31', '100.107.56.36'])
        self.assertEqual([row['offset'] for row in rows], [1, 2])

    def test_endpoint_order_follows_priority_not_region(self):
        _, r = database()
        # REGION is only a cold-start hint; a readable directory wins.
        self.assertEqual(r.endpoint_order('hk'), ('wuzhucloud-hk', 'svrst'))
        self.assertEqual(r.endpoint_order('us'), ('wuzhucloud-hk', 'svrst'))

    def test_aliases_are_exact(self):
        d, r = database()
        for host in ['223', '100', 'mysql', '223.1.2.3', '100.1.2.3']:
            with self.assertRaises(ValueError):
                r.endpoint_of(host)
        self.assertEqual(r.endpoint_of('MYSQL.31411414.XYZ.'), 'wuzhucloud-hk')
        self.assertEqual(r.endpoint_of('svrst.taila1c299.ts.net'), 'svrst')

    def test_retired_backup_is_not_selectable(self):
        _, r = database()
        with self.assertRaises(ValueError):
            r.endpoint_of('223.254.145.145')

    def test_session_parity_matches_priority_rank(self):
        _, r = database()
        self.assertIn('auto_increment_offset=1', r.session_init_command('wuzhucloud-hk'))
        self.assertIn('auto_increment_offset=2', r.session_init_command('svrst'))
        self.assertIn("time_zone='+08:00'", r.session_init_command('wuzhucloud-hk'))

    def test_unknown_endpoint_has_no_parity(self):
        _, r = database()
        with self.assertRaises(ValueError):
            r.session_init_command('hk')


class TransportClassificationTests(unittest.TestCase):
    def test_wrapped_permissions_are_not_transport(self):
        _, r = database()
        for code in [1044, 1045, 1049, 1142]:
            self.assertFalse(r._connectivity_error(wrapped(code)))
        for code in [2002, 2003, 2005, 2006, 2013, 2055]:
            self.assertTrue(r._connectivity_error(wrapped(code)))


class EngineTests(unittest.TestCase):
    def test_engines_exist_for_every_directory_endpoint(self):
        d, _ = database()
        self.assertTrue(d._DIRECTORY_MODE)
        for row in _endpoints():
            self.assertIn(row, d._ENGINES)

    def test_dsn_turns_off_directory_mode(self):
        d, _ = database('mysql+asyncmy://test:test@100.105.186.31/test')
        self.assertFalse(d._DIRECTORY_MODE)
        self.assertIsNone(d.standby_engine)


def _endpoints():
    _, r = database()
    return [row['name'] for row in r.endpoints()]


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_permission_failure_does_not_select_standby(self):
        d, r = database()
        calls = []

        class Session:
            closed = False

            async def connection(self):
                raise wrapped(1044)

            async def close(self):
                self.closed = True

        session = Session()

        def factory(endpoint):
            calls.append(endpoint)
            return lambda: session

        d.session_factory_for = factory
        r.health._down_until.clear()
        with self.assertRaises(OperationalError):
            await d.open_session()
        self.assertEqual(calls, ['wuzhucloud-hk'])
        self.assertTrue(session.closed)

    async def test_connect_failure_falls_back_before_returning_idle_session(self):
        d, r = database()
        calls = []

        class Session:
            def __init__(self, fail=False):
                self.fail = fail
                self.active = False
                self.closed = False

            async def connection(self):
                if self.fail:
                    raise wrapped(2003)
                self.active = True

            async def rollback(self):
                self.active = False

            async def close(self):
                self.closed = True

        first, second = Session(True), Session()

        def factory(endpoint):
            calls.append(endpoint)
            return lambda: first if endpoint == 'wuzhucloud-hk' else second

        d.session_factory_for = factory
        r.health._down_until.clear()
        self.assertIs(await d.open_session(), second)
        self.assertEqual(calls, ['wuzhucloud-hk', 'svrst'])
        self.assertTrue(first.closed)
        self.assertFalse(second.active)

    async def test_startup_uses_reachable_session_and_commits_then_closes(self):
        d, _ = database()
        calls = []

        class Conn:
            dialect = types.SimpleNamespace(name='sqlite')

            async def run_sync(self, fn):
                calls.append('ddl')

        class Session:
            async def connection(self):
                return Conn()

            async def commit(self):
                calls.append('commit')

            async def close(self):
                calls.append('close')

        async def open_session():
            calls.append('reachable')
            return Session()

        d.open_session = open_session
        await d.init_db()
        self.assertEqual(calls, ['reachable', 'ddl', 'commit', 'close'])


if __name__ == '__main__':
    unittest.main()
