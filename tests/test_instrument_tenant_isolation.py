from tests import support
"""Tenant regression tests for minimal entry and NAV workers; synthetic data only."""
from datetime import datetime
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import Handler, Store, ThreadingHTTPServer, TZ, today
import fund_updates
import instrument_resolver
from multiuser_auth import MultiUserAuth, TenantRegistry
from personal_auth import cookie_name


class InstrumentTenantIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = Store(self.root / 'assets.sqlite3', seed=False)
        self.auth = MultiUserAuth(self.root / 'auth.sqlite3')
        self.primary = self.auth.provision_primary('owner', support.PASSWORD)
        support.open_registration(self.auth)
        self.uid = self.auth.register('alice', 'synthetic-user-password')
        self.started = []
        self.registry = TenantRegistry(self.auth, self.owner, self.started.append)
        self.tenant = self.registry.for_user({'id': self.uid, 'username': 'alice', 'role': 'user'})
        with self.owner.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', ('CNY', 1, today(), 'test', ''))
            self.owner_aid = self.owner.account(db, 'Primary-only account', 'CNY')
        with self.tenant.db() as db:
            self.own_aid = self.tenant.account(db, 'Alice-only account', 'CNY')
        self.owner_pid = self.owner.save_position(self.fund(self.owner_aid, quantity=100))
        self.owner.capture()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.store = self.owner
        self.server.auth = self.auth
        self.server.tenants = self.registry
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        token = self.auth.login('alice', 'synthetic-user-password', self.origin)
        self.cookie = cookie_name(self.origin) + '=' + token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    @staticmethod
    def fund(aid, quantity=10):
        return {'account_id': aid, 'name': 'Synthetic fund A', 'symbol': '990001',
                'quote_symbol': '990001', 'currency': 'CNY', 'quantity': quantity,
                'price': 1, 'provider': 'fund_nav', 'quote_date': today(),
                'asset_class': 'equity', 'strategy': 'index'}

    @staticmethod
    def preview():
        return {'position': {'name': 'Synthetic resolved fund A', 'symbol': '990001',
                'quote_symbol': '990001', 'currency': 'CNY', 'provider': 'fund_nav',
                'price': 1.25, 'quote_date': today(), 'quote_source': 'synthetic formal NAV',
                'asset_class': 'equity', 'strategy': 'index', 'region': 'US',
                'investment_style': 'core', 'exposure_group': 'sp500', 'issuer': ''},
                'needs_confirmation': False, 'warnings': [], 'identification': {}}

    def request(self, path, data):
        con = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        con.request('POST', path, json.dumps(data), {'Host': self.origin.split('://')[1],
                    'Origin': self.origin, 'X-JieFolio-App': '1', 'Content-Type': 'application/json',
                    'Cookie': self.cookie})
        response = con.getresponse()
        status, body = response.status, json.loads(response.read())
        con.close()
        return status, body

    @staticmethod
    def digest(store):
        with store.db() as db:
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('accounts', 'positions', 'ledger', 'snapshots', 'monthly_archives', 'settings')}

    def test_resolve_ignores_submitted_tenant_selector_and_writes_neither_ledger(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.tenant)
        seen = []
        def identify(store, data):
            seen.append(store)
            return self.preview()
        with patch('instrument_resolver.resolve', side_effect=identify):
            status, body = self.request('/api/instruments/resolve', {'kind': 'fund', 'code': '990001',
                'account_id': self.owner_aid, 'user_id': self.primary, 'username': 'owner', 'tenant': self.primary})
        self.assertEqual(status, 200, body)
        self.assertEqual(seen, [self.tenant])
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.tenant), own_before)

    def test_private_product_search_uses_only_the_signed_in_ledger(self):
        def bank(store, aid, name):
            return store.save_position({'account_id': aid, 'name': name, 'symbol': '182681043A',
                'currency': 'CNY', 'quantity': 1, 'price': 1234.56,
                'asset_class': 'wealth', 'provider': 'manual', 'amount_only': True})
        owner_bank = bank(self.owner, self.owner_aid, 'OWNER_PRIVATE_BANK_PRODUCT')
        own_bank = bank(self.tenant, self.own_aid, 'ALICE_PRIVATE_BANK_PRODUCT')
        owner_before, own_before = self.digest(self.owner), self.digest(self.tenant)
        status, result = self.request('/api/instruments/search', {'kind': 'amount',
            'query': '182681043A', 'user_id': self.primary, 'account_id': self.owner_aid})
        self.assertEqual(status, 200)
        self.assertEqual([item['existing_position_id'] for item in result['items']], [own_bank])
        text = json.dumps(result)
        self.assertNotIn(owner_bank, text)
        self.assertNotIn('OWNER_PRIVATE_BANK_PRODUCT', text)
        self.assertNotIn('1234.56', text)
        self.assertNotIn(self.owner_aid, text)
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.tenant), own_before)

    def test_search_is_read_only_and_keeps_the_non_six_digit_hint(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.tenant)
        status, result = self.request('/api/instruments/search', {'kind': 'fund', 'query': '182681043A'})
        self.assertEqual(status, 200)
        self.assertEqual(result['items'], [])
        self.assertEqual(result['entry_hint']['code'], '182681043A')
        self.assertFalse(result['entry_hint']['identity_confirmed'])
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.tenant), own_before)

    def test_search_rejects_anonymous_access(self):
        con = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        con.request('POST', '/api/instruments/search', json.dumps({'kind': 'amount', 'query': '测试'}),
            {'Host': self.origin.split('://')[1], 'Origin': self.origin,
             'X-JieFolio-App': '1', 'Content-Type': 'application/json'})
        response = con.getresponse()
        self.assertEqual(response.status, 401)
        response.read()
        con.close()

    def test_minimal_save_with_primary_account_id_cannot_write_primary_ledger(self):
        before = self.digest(self.owner)
        with patch('instrument_resolver.resolve', return_value=self.preview()) as identify:
            status, body = self.request('/api/positions', {**self.fund(self.owner_aid),
                'instrument_kind': 'fund', 'instrument_code': '990001', 'user_id': self.primary})
        self.assertEqual(status, 400, body)
        self.assertIs(identify.call_args.args[0], self.tenant)
        self.assertEqual(self.digest(self.owner), before)
        with self.tenant.db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM positions').fetchone())

    def test_minimal_save_to_own_account_changes_only_current_tenant(self):
        before = self.digest(self.owner)
        with patch('instrument_resolver.resolve', return_value=self.preview()):
            status, body = self.request('/api/positions', {**self.fund(self.own_aid),
                'instrument_kind': 'fund', 'instrument_code': '990001',
                'user_id': self.primary, 'account': 'Primary-only account'})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.digest(self.owner), before)
        with self.tenant.db() as db:
            row = db.execute('SELECT account_id,price,quantity FROM positions WHERE id=?', (body['id'],)).fetchone()
        self.assertEqual(tuple(row), (self.own_aid, 1.25, 10))

    def test_primary_position_id_cannot_be_edited_through_minimal_user_save(self):
        before = self.digest(self.owner)
        with patch('instrument_resolver.resolve', return_value=self.preview()):
            status, body = self.request('/api/positions/' + self.owner_pid, {**self.fund(self.own_aid),
                'instrument_kind': 'fund', 'instrument_code': '990001', 'user_id': self.primary})
        self.assertEqual(status, 400, body)
        self.assertEqual(self.digest(self.owner), before)

    def test_new_user_cannot_reuse_primary_futu_context_or_metadata_cache(self):
        self.assertFalse(self.tenant.allow_local_broker)
        self.assertIsNot(self.tenant.integrations.cache, self.owner.integrations.cache)
        self.assertNotEqual(self.tenant.integrations.vault.directory, self.owner.integrations.vault.directory)
        with self.tenant.db() as db:
            self.tenant.put_setting(db, 'stock_source', 'futu')
        self.owner.integrations.cache[('futu_snapshot', 'VOO')] = ('sentinel', {'private_owner_only': True})
        with patch.object(self.tenant.integrations, 'futu', return_value=object()), \
             patch('connectors.socket.create_connection') as connect, \
             self.assertRaises(instrument_resolver.ResolutionError):
            instrument_resolver.resolve(self.tenant, {'kind': 'stock', 'code': 'VOO'})
        connect.assert_not_called()
        self.assertEqual(self.tenant.integrations.cache, {})

    def test_nav_due_and_background_registry_stay_in_current_tenant(self):
        pid = self.tenant.save_position(self.fund(self.own_aid, quantity=12.5))
        with self.tenant.db() as db:
            self.tenant.put_setting(db, 'auto_sync', True)
        before = self.digest(self.owner)
        self.assertEqual(self.started, [self.tenant])
        with patch('instrument_resolver.assert_unit_nav_fund', return_value={}), \
             patch.object(self.tenant.integrations, 'quote', return_value=(1.5, today(), 'CNY', 'synthetic formal NAV')) as own_quote, \
             patch.object(self.owner.integrations, 'quote') as owner_quote:
            self.assertTrue(fund_updates.due(self.tenant, datetime(2026, 11, 7, 22, 30, tzinfo=TZ)))
        self.assertEqual(own_quote.call_count, 1)
        owner_quote.assert_not_called()
        self.assertEqual(self.digest(self.owner), before)
        with self.tenant.db() as db:
            own = db.execute('SELECT quantity,price FROM positions WHERE id=?', (pid,)).fetchone()
        self.assertEqual(tuple(own), (12.5, 1.5))


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
