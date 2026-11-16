import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool
import pymysql

ROOT=Path(__file__).resolve().parents[1]


def load(name, path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec);sys.modules[name]=module
    spec.loader.exec_module(module);return module


def database(dsn=''):
    pkg=types.ModuleType('regional_test_app');pkg.__path__=[str(ROOT/'dispatcher/app')]
    sys.modules[pkg.__name__]=pkg
    config=types.ModuleType(pkg.__name__+'.config')
    config.settings=types.SimpleNamespace(database_url=dsn,mysql_user='test',mysql_password='test',
        mysql_host='223.254.145.145',mysql_secondary_host='100.107.56.36',mysql_port=3306,
        mysql_secondary_port=3307,mysql_database='test',mysql_region='hk')
    sys.modules[config.__name__]=config
    regional=load(pkg.__name__+'.db_regional',ROOT/'dispatcher/app/db_regional.py')
    module=load(pkg.__name__+'.database',ROOT/'dispatcher/app/database.py')
    return module,regional


def wrapped(code):
    return OperationalError(None,None,pymysql.err.OperationalError(code,'probe'))


class NativeTests(unittest.TestCase):
    def test_wrapped_permissions_are_not_transport(self):
        _,r=database()
        for code in [1044,1045,1049,1142]:self.assertFalse(r._connectivity_error(wrapped(code)))
        for code in [2002,2003,2005,2006,2013,2055]:self.assertTrue(r._connectivity_error(wrapped(code)))

    def test_aliases_are_exact(self):
        d,r=database()
        for host in ['223','100','mysql','223.1.2.3','100.1.2.3']:
            with self.assertRaises(ValueError):r.endpoint_of(host)
        self.assertEqual(r.endpoint_of('MYSQL.31411414.XYZ.'),'hk')

    def test_dsn_turns_off_secondary_and_secondary_port_is_respected(self):
        d,r=database('mysql+asyncmy://test:test@223.254.145.145/test')
        self.assertFalse(d._REGIONAL);self.assertIsNone(d.standby_engine)
        d,r=database()
        self.assertEqual(d.standby_engine.url.port,3307)
        self.assertIsInstance(d.standby_engine.pool,NullPool)
        self.assertIn("time_zone='+08:00'",r.session_init_command('hk'))


    def test_retention_rejects_unrelated_addresses(self):
        d=load('test_retention_aliases',ROOT/'scripts/db_regional.py')
        for host in ['223.1.2.3','100.1.2.3','mysql']:
            with self.assertRaises(ValueError):d.endpoint_of(host)



class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_permission_failure_does_not_select_standby(self):
        d,r=database();calls=[]
        class Session:
            closed=False
            async def connection(self):raise wrapped(1044)
            async def close(self):self.closed=True
        session=Session()
        def factory(endpoint):calls.append(endpoint);return lambda:session
        d.session_factory_for=factory
        with self.assertRaises(OperationalError):await d.open_session()
        self.assertEqual(calls,['hk']);self.assertTrue(session.closed)

    async def test_connect_failure_falls_back_before_returning_idle_session(self):
        d,r=database();calls=[]
        class Session:
            def __init__(self,fail=False):self.fail=fail;self.active=False;self.closed=False
            async def connection(self):
                if self.fail:raise wrapped(2003)
                self.active=True
            async def rollback(self):self.active=False
            async def close(self):self.closed=True
        first,second=Session(True),Session()
        def factory(endpoint):calls.append(endpoint);return lambda:first if endpoint=='hk' else second
        d.session_factory_for=factory
        self.assertIs(await d.open_session(),second)
        self.assertEqual(calls,['hk','us']);self.assertTrue(first.closed);self.assertFalse(second.active)

    async def test_startup_uses_reachable_session_and_commits_then_closes(self):
        d,r=database();calls=[]
        class Conn:
            dialect=types.SimpleNamespace(name='sqlite')
            async def run_sync(self,fn):calls.append('ddl')
        class Session:
            async def connection(self):return Conn()
            async def commit(self):calls.append('commit')
            async def close(self):calls.append('close')
        async def open_session():calls.append('reachable');return Session()
        d.open_session=open_session
        await d.init_db()
        self.assertEqual(calls,['reachable','ddl','commit','close'])


if __name__=='__main__':unittest.main()
