import secrets
from tests import support
"""Only temporary synthetic ledgers; background callbacks never fetch data."""
from pathlib import Path
import tempfile
import unittest

from app import Store
from multiuser_auth import MultiUserAuth,TenantRegistry
from personal_auth import AuthError

PASSWORD=secrets.token_urlsafe(24)

class TenantBackgroundLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.auth=MultiUserAuth(self.root/'auth.sqlite3')
        self.primary_id=self.auth.provision_primary('primary',support.PASSWORD)
        support.open_registration(self.auth)
        self.primary=Store(self.root/'assets.sqlite3',seed=False)
        with self.primary.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('USD',7,'2026-11-01','synthetic primary reference',''))
            self.primary.account(db,'synthetic primary private account','USD')
        self.started=[]
        self.registry=TenantRegistry(self.auth,self.primary,self.started.append)

    def user(self,name,existing=True,active=True):
        ident=self.auth.register(name,PASSWORD)
        if not active:
            with self.auth.db() as db:db.execute('UPDATE users SET active=0 WHERE id=?',(ident,))
        path=self.root/'users'/ident/'assets.sqlite3'
        store=Store(path,seed=False) if existing else None
        if store:
            with store.db() as db:
                store.put_setting(db,'initialized',False)
                store.put_setting(db,'baseline_date','2020-01-02')
                store.put_setting(db,'synthetic_private_setting','retained')
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('CNY',1,'2020-01-02','synthetic own baseline',''))
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('USD',6,'2020-01-02','synthetic own reference',''))
                store.account(db,'synthetic '+name+' own account','CNY')
        return dict(id=ident,username=name,role='user'),path,store

    @staticmethod
    def saved(store):
        with store.db() as db:
            return {table:[tuple(row) for row in db.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                    for table in ('settings','accounts','positions','ledger','fx','snapshots','portfolio_baseline')}

    def test_startup_restores_only_active_existing_ledgers_without_login(self):
        alice,path,original=self.user('alice');before=self.saved(original)
        disabled,disabled_path,_=self.user('disabled',active=False)
        unused,unused_path,_=self.user('unused',existing=False)
        restored=self.registry.startup_existing()
        self.assertEqual(len(restored),1);store=restored[0]
        self.assertEqual(store.path,path);self.assertFalse(store.allow_local_broker)
        self.assertEqual(self.started,[store]);self.assertEqual(self.saved(store),before)
        self.assertFalse(unused_path.exists());self.assertNotIn(disabled['id'],self.registry.stores)
        self.assertNotIn(self.primary,restored);self.assertEqual(self.registry.startup_errors,{})
        self.assertEqual(self.registry.startup_existing(),[store])
        self.assertIs(self.registry.for_user(alice),store)
        self.assertEqual(self.started,[store])

    def test_reopening_existing_user_keeps_private_dates_and_rates(self):
        principal,path,old=self.user('alice');before=self.saved(old)
        store=self.registry.for_user(principal)
        self.assertEqual(self.saved(store),before)
        self.assertTrue(store.background_allowed())
        self.assertEqual(self.started,[store])
        with store.db() as db:
            self.assertEqual(db.execute('SELECT name FROM accounts').fetchone()[0],'synthetic alice own account')

    def test_background_gate_tracks_disable_and_reenable_without_duplicate_workers(self):
        principal,_,_=self.user('alice')
        store=self.registry.for_user(principal)
        self.assertTrue(self.registry.is_active(store))
        with self.auth.db() as db:db.execute('UPDATE users SET active=0 WHERE id=?',(principal['id'],))
        self.assertFalse(store.background_allowed());self.assertFalse(self.registry.is_active(store))
        with self.assertRaises(AuthError):self.registry.for_user(principal)
        self.assertEqual(self.registry.startup_existing(),[])
        with self.auth.db() as db:db.execute('UPDATE users SET active=1 WHERE id=?',(principal['id'],))
        self.assertTrue(store.background_allowed());self.assertIs(self.registry.for_user(principal),store)
        self.assertEqual(self.started,[store])
        self.assertFalse(self.registry.is_active(Store(self.root/'unbound.sqlite3',seed=False)))

    def test_one_failed_worker_does_not_block_other_existing_users(self):
        bad,_,_=self.user('bad');good,good_path,_=self.user('good')
        def start(store):
            if store.path.parent.name==bad['id']:raise RuntimeError('synthetic worker failure')
            self.started.append(store)
        self.registry.start_background=start
        restored=self.registry.startup_existing()
        self.assertEqual([store.path for store in restored],[good_path])
        self.assertEqual(self.registry.startup_errors,{bad['id']:'RuntimeError'})
        self.assertEqual(self.started,restored)


if __name__=='__main__':unittest.main()
