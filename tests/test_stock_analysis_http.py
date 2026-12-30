import secrets
from tests import support
"""Stock research routes use isolated ledgers and never place or record trades.

All securities, prices and credentials here are synthetic. Provider refresh is
patched at the HTTP dispatch boundary; no external network or broker is used.
"""
from datetime import date, timedelta
import http.client
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import Handler, Store, ThreadingHTTPServer, today
from multiuser_auth import MultiUserAuth, TenantRegistry
from personal_auth import cookie_name
import stock_analysis
from tests.test_stock_analysis import research


PASSWORD = secrets.token_urlsafe(24)

class StockAnalysisHTTPTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import patch as patch_candidate
        self.enterContext(patch_candidate('dividend_discovery.DEFAULT_CANDIDATES',
            (('600036.SS','CNY','Fixture','TEST','CN'),)))
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.owner = Store(self.root / 'assets.sqlite3', seed=False)
        self.auth = MultiUserAuth(self.root / 'auth.sqlite3')
        self.primary_id = self.auth.provision_primary('owner', support.PASSWORD)
        support.open_registration(self.auth)
        self.user_id = self.auth.register('alice', PASSWORD)
        self.registry = TenantRegistry(self.auth, self.owner)
        self.own = self.registry.for_user({'id': self.user_id, 'username': 'alice', 'role': 'user'})
        for store in (self.owner, self.own):
            with store.db() as db:
                for currency, rate in (('CNY', 1), ('USD', 7), ('HKD', .9)):
                    db.execute('INSERT OR REPLACE INTO fx VALUES(?,?,?,?,?)',
                               (currency, rate, today(), 'synthetic', ''))
        self.owner_pid = self.stock(self.owner, 'AAPL', name='OWNER_PRIVATE_STOCK', account='Owner broker')
        self.orbt_first = self.stock(self.own, 'ORBT', quantity=10, price=100, cost=800,
                                     issuer='Synthetic Orbit', account='Alice broker one')
        self.orbt_second = self.stock(self.own, 'US.ORBT', quantity=20, price=110, cost=1800,
                                      issuer='Synthetic Orbit', account='Alice broker two')
        self.hk = self.stock(self.own, '9990.HK', currency='HKD', quantity=5, price=100, cost=400,
                             issuer='Synthetic Orbit', account='Alice HK broker')
        self.stock(self.own, 'VOO', name='Synthetic ETF', strategy='index')
        self.stock(self.own, '990001', name='Synthetic fund', currency='CNY', provider='fund_nav')
        self.stock(self.own, 'SNAP', name='Synthetic unconfirmed balance', is_snapshot=True)
        self.stock(self.own, 'ZERO', quantity=0)
        inactive = self.stock(self.own, 'OLD')
        with self.own.db() as db:
            db.execute('UPDATE positions SET active=0 WHERE id=?', (inactive,))
        self.own.save_position(dict(account='Alice cash', name='Synthetic cash', symbol='CASH',
                                   currency='CNY', asset_class='cash', strategy='other', provider='manual',
                                   quantity=1, price=100000, quote_date=today()))
        self.duplicate_watch = self.watch(self.own, 'ORBT')
        self.watch_only = self.watch(self.own, 'MSFT')
        self.watch(self.own, 'SPY', strategy='index')
        archived = self.watch(self.own, 'NVDA')
        with self.own.db() as db:
            db.execute('UPDATE watchlist SET active=0 WHERE id=?', (archived,))
            db.execute('INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)',
                       ('yahoo', 'ORBT', 'USD', json.dumps({'price': 123, 'quote_date': today(),
                                                          'currency': 'USD', 'source': 'synthetic'}), today(), ''))
        self.owner.capture()
        self.own.capture()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.store, self.server.auth, self.server.tenants = self.owner, self.auth, self.registry
        self.origin = 'http://127.0.0.1:' + str(self.server.server_port)
        token = self.auth.login('alice', PASSWORD, self.origin)
        self.cookie = cookie_name(self.origin) + '=' + token
        self.thread = threading.Thread(target=lambda: self.server.serve_forever(poll_interval=.02), daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    @staticmethod
    def stock(store, symbol, name=None, currency='USD', quantity=1, price=100, cost=80,
              issuer='', account='Alice default', strategy='direct', provider='yahoo', is_snapshot=False):
        return store.save_position(dict(account=account, name=name or 'Synthetic ' + symbol,
                                       symbol=symbol, quote_symbol=symbol, currency=currency,
                                       quantity=quantity, price=price, cost_basis=cost,
                                       asset_class='equity', strategy=strategy, provider=provider,
                                       quote_date=today(), issuer=issuer, is_snapshot=is_snapshot))

    @staticmethod
    def watch(store, symbol, strategy='direct'):
        return store.tools.save_watch(dict(name='Synthetic watch ' + symbol, symbol=symbol,
                                            currency='USD', provider='yahoo', asset_class='equity',
                                            strategy=strategy, region='US'))

    @staticmethod
    def digest(store):
        with store.db() as db:
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table + ' ORDER BY rowid')]
                    for table in ('accounts', 'positions', 'ledger', 'snapshots', 'portfolio_baseline',
                                  'monthly_archives', 'settings', 'watchlist', 'market_profiles')}

    def request(self, path='/api/stock-analysis', data=None, authenticated=True, headers=None):
        request_headers = {'Host': self.origin.split('://', 1)[1]}
        if authenticated:
            request_headers['Cookie'] = self.cookie
        if data is not None:
            request_headers.update({'Origin': self.origin, 'Content-Type': 'application/json', 'X-JieFolio-App': '1'})
        request_headers.update(headers or {})
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=10)
        connection.request('GET' if data is None else 'POST', path,
                           None if data is None else json.dumps(data).encode(), request_headers)
        response = connection.getresponse()
        status, response_headers, raw = response.status, dict(response.getheaders()), response.read()
        connection.close()
        body = json.loads(raw) if response_headers.get('Content-Type', '').startswith('application/json') else raw
        return status, response_headers, body

    def test_positions_are_automatically_included_with_cross_account_watch_dedup(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        status, headers, body = self.request()
        self.assertEqual(status, 200, body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        for key in ('items', 'attention', 'coverage', 'needs_refresh', 'running', 'progress', 'updated_at', 'method'):
            self.assertIn(key, body)
        rows = {row['key']: row for row in body['items']}
        self.assertEqual(set(rows), {'ORBT|USD', '9990.HK|HKD', 'MSFT|USD'})
        orbt = rows['ORBT|USD']
        self.assertTrue(orbt['held'])
        self.assertTrue(orbt['watched'])
        self.assertEqual(set(orbt['position_ids']), {self.orbt_first, self.orbt_second})
        # Both ORBT and US.ORBT unify to the same deterministic USD price (110): (10+20)*110*7 = 23100.
        self.assertAlmostEqual(orbt['portfolio']['value_cny'], 23100)
        self.assertEqual(len(orbt['portfolio']['accounts']), 2)
        self.assertTrue(rows['9990.HK|HKD']['held'])
        self.assertFalse(rows['MSFT|USD']['held'])
        self.assertTrue(rows['MSFT|USD']['watched'])
        self.assertTrue({row['key'] for row in body['attention']} <= {'ORBT|USD', '9990.HK|HKD'})
        self.assertTrue(all(row['held'] for row in body['attention']))
        self.assertNotIn('OWNER_PRIVATE_STOCK', json.dumps(body))
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_anonymous_access_cannot_read_or_write_research(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        self.assertEqual(self.request(authenticated=False)[0], 401)
        payload = {'symbol': 'ORBT', 'currency': 'USD', 'thesis': 'Synthetic thesis'}
        with patch('stock_analysis.start_refresh') as refresh:
            for path in ('/api/stock-analysis/refresh', '/api/stock-analysis/thesis'):
                status, _, body = self.request(path, payload, authenticated=False)
                self.assertEqual(status, 401, body)
            refresh.assert_not_called()
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_tenant_selectors_neither_read_owner_holdings_nor_write_owner_thesis(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        status, _, body = self.request('/api/stock-analysis?user_id=' + self.primary_id + '&tenant=' + self.primary_id)
        self.assertEqual(status, 200, body)
        self.assertNotIn('AAPL|USD', {row['key'] for row in body['items']})
        status, _, body = self.request('/api/stock-analysis/thesis',
            {'symbol': 'AAPL', 'currency': 'USD', 'thesis': 'Attempted cross-tenant note',
             'user_id': self.primary_id, 'tenant': self.primary_id, 'position_id': self.owner_pid})
        self.assertEqual(status, 400, body)
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_refresh_dispatch_is_current_tenant_only_and_preserves_financial_state(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        payload = {'symbol': 'ORBT', 'currency': 'USD', 'user_id': self.primary_id}
        with patch('stock_analysis.start_refresh', return_value={'ok': True, 'running': True}) as refresh:
            status, _, body = self.request('/api/stock-analysis/refresh', payload)
        self.assertEqual(status, 202, body)
        self.assertTrue(body['running'])
        refresh.assert_called_once_with(self.own, payload)
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_thesis_saves_only_independent_research_and_is_visible_only_to_own_user(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        review = (date.fromisoformat(today()) + timedelta(days=30)).isoformat()
        payload = dict(symbol='ORBT', currency='USD', thesis='ALICE_PRIVATE_THESIS', review_date=review,
                       conditions={'max_weight_percent': 20, 'max_drawdown_percent': 15})
        status, _, result = self.request('/api/stock-analysis/thesis', payload)
        self.assertEqual(status, 200, result)
        status, _, result = self.request()
        self.assertEqual(status, 200, result)
        row = next(x for x in result['items'] if x['key'] == 'ORBT|USD')
        self.assertEqual(row['thesis']['text'], payload['thesis'])
        self.assertEqual(row['thesis']['review_date'], review)
        self.assertEqual(row['thesis']['conditions'], payload['conditions'])
        owner_token = self.auth.login('owner', support.PASSWORD, self.origin)
        owner_cookie = cookie_name(self.origin) + '=' + owner_token
        status, _, result = self.request(headers={'Cookie': owner_cookie})
        self.assertEqual(status, 200, result)
        self.assertNotIn('ALICE_PRIVATE_THESIS', json.dumps(result))
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_invalid_thesis_conditions_scope_and_origin_leave_finances_unchanged(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        valid = dict(symbol='ORBT', currency='USD', thesis='Synthetic thesis', review_date='', conditions={})
        invalid = [dict(valid, thesis='x' * 2001),
                   dict(valid, review_date=(date.fromisoformat(today())-timedelta(days=1)).isoformat()),
                   dict(valid, conditions={'max_weight_percent': 0}),
                   dict(valid, conditions={'max_drawdown_percent': 101}),
                   dict(valid, conditions={'max_drawdown_percent': 'not-a-number'}),
                   dict(valid, symbol='VOO'), dict(valid, symbol='NVDA'), dict(valid, symbol='UNKNOWN')]
        for payload in invalid:
            status, _, result = self.request('/api/stock-analysis/thesis', payload)
            self.assertEqual(status, 400, (payload, result))
        self.assertEqual(self.request('/api/stock-analysis/thesis', valid,
                                     headers={'Origin': 'https://invalid.example.invalid'})[0], 403)
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_active_watch_only_can_have_research_without_creating_a_position(self):
        owner_before, own_before = self.digest(self.owner), self.digest(self.own)
        status, _, result = self.request('/api/stock-analysis/thesis',
            dict(symbol='MSFT', currency='USD', thesis='Watch-only research', review_date='', conditions={}))
        self.assertEqual(status, 200, result)
        status, _, result = self.request()
        self.assertEqual(status, 200, result)
        row = next(x for x in result['items'] if x['key'] == 'MSFT|USD')
        self.assertFalse(row['held'])
        self.assertEqual(row['thesis']['text'], 'Watch-only research')
        self.assertEqual(self.digest(self.owner), owner_before)
        self.assertEqual(self.digest(self.own), own_before)

    def test_unwatched_ranking_candidate_is_selectable_without_financial_or_watch_writes(self):
        owner_before,own_before=self.digest(self.owner),self.digest(self.own)
        status,_,body=self.request('/api/stock-analysis?symbol=600036.SS&currency=CNY')
        self.assertEqual(status,200,body);self.assertEqual(body['coverage']['total'],1)
        row=body['items'][0]
        self.assertEqual(row['analysis_scope'],'ranking');self.assertFalse(row['held']);self.assertFalse(row['watched'])
        self.assertEqual(row['position_ids'],[]);self.assertEqual(row['watch_ids'],[])
        self.assertTrue(body['needs_refresh']);self.assertIn('running',body)
        status,_,general=self.request()
        self.assertNotIn('600036.SS|CNY',{r['key'] for r in general['items']})
        self.assertEqual(self.digest(self.owner),owner_before);self.assertEqual(self.digest(self.own),own_before)

    def test_selected_candidate_refresh_and_thesis_stay_in_current_tenant_research(self):
        owner_before,own_before=self.digest(self.owner),self.digest(self.own)
        original_start=stock_analysis.start_refresh
        with patch('stock_research_data.fetch_research',return_value=research('600036.SS','CNY')) as fetch:
            with patch('stock_analysis.start_refresh',side_effect=lambda store,data:original_start(store,data,background=False)):
                status,_,body=self.request('/api/stock-analysis/refresh',{'symbol':'600036.SS','currency':'CNY'})
        self.assertEqual(status,202,body);fetch.assert_called_once()
        status,_,body=self.request('/api/stock-analysis?symbol=600036.SS&currency=CNY')
        self.assertEqual(status,200,body);self.assertEqual(len(body['items'][0]['history']),1)
        payload=dict(symbol='600036.SS',currency='CNY',thesis='PRIVATE_RANKING_THESIS',review_date='',conditions={})
        status,_,body=self.request('/api/stock-analysis/thesis',payload)
        self.assertEqual(status,200,body);self.assertEqual(body['item']['thesis']['text'],payload['thesis'])
        token=self.auth.login('owner',support.PASSWORD,self.origin)
        status,_,owner=self.request('/api/stock-analysis?symbol=600036.SS&currency=CNY',headers={'Cookie':cookie_name(self.origin)+'='+token})
        self.assertEqual(status,200,owner);self.assertNotIn('PRIVATE_RANKING_THESIS',json.dumps(owner))
        self.assertEqual(owner['items'][0]['history'],[])
        self.assertEqual(self.digest(self.owner),owner_before);self.assertEqual(self.digest(self.own),own_before)

    def test_public_candidate_rejects_unknown_code_etf_and_market_mismatch(self):
        before=self.digest(self.own)
        for symbol,currency in [('UNKNOWN','USD'),('VOO','USD'),('600036.SS','USD')]:
            status,_,body=self.request('/api/stock-analysis?symbol='+symbol+'&currency='+currency)
            self.assertEqual(status,400,body)
            with patch('stock_research_data.fetch_research') as fetch:
                status,_,body=self.request('/api/stock-analysis/refresh',{'symbol':symbol,'currency':currency})
            self.assertEqual(status,400,body);fetch.assert_not_called()
        raw=research('600036.SS','CNY');raw['security_type']='ETF'
        with self.own.db() as db:
            db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',('600036.SS','CNY',json.dumps(raw),today(),''))
        self.assertEqual(self.request('/api/stock-analysis?symbol=600036.SS&currency=CNY')[0],400)
        self.assertEqual(self.digest(self.own),before)

    def test_employer_grants_do_not_turn_zero_personal_cost_into_infinite_profit(self):
        with self.own.db() as db:
            aids = [r[0] for r in db.execute('SELECT account_id FROM positions WHERE id IN (?,?)',
                                           (self.orbt_first, self.orbt_second))]
            self.own.put_setting(db, 'employer_grant_accounts', aids)
            db.execute('UPDATE positions SET cost_basis=0 WHERE id IN (?,?)', (self.orbt_first, self.orbt_second))
        before = self.digest(self.own)
        status, _, result = self.request()
        self.assertEqual(status, 200, result)
        row = next(x for x in result['items'] if x['key'] == 'ORBT|USD')
        self.assertTrue(row['portfolio']['employer_grant'])
        self.assertIsNone(row['portfolio']['return_on_cost'])
        self.assertIsNone(row['portfolio']['profit_cny'])
        self.assertEqual(self.digest(self.own), before)


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
