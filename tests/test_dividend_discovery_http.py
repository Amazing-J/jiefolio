"""Authenticated/same-origin HTTP contract for dividend discovery."""
import json
import unittest
from unittest.mock import patch

import tests.test_fund_discovery_http as fund_http
from tests.test_dividend_discovery import stock
from personal_auth import PersonalAuth


class DividendDiscoveryHTTPTests(unittest.TestCase):
    request = fund_http.FundDiscoveryHTTPTests.request
    digest = fund_http.FundDiscoveryHTTPTests.digest
    tearDown = fund_http.FundDiscoveryHTTPTests.tearDown

    def setUp(self):
        fund_http.FundDiscoveryHTTPTests.setUp(self)
        with self.store.db() as db:
            for symbol in ('AAA','BBB','CCC'):
                row = stock(symbol)
                db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',
                           (symbol,'USD',json.dumps(row),row['history'][-1]['date'],''))

    def test_dividend_get_is_read_only_and_market_checked(self):
        before = self.digest()
        status,headers,body = self.request('/api/dividend-discovery?market=USD')
        self.assertEqual(status,200,body)
        self.assertEqual(headers['Cache-Control'],'no-store')
        self.assertEqual(body['coverage']['ranked'],3)
        self.assertEqual(len(body['items'][0]['score_components']),5)
        self.assertNotIn('history',body['items'][0])
        self.assertEqual(self.request('/api/dividend-discovery?market=BAD')[0],400)
        self.assertEqual(before,self.digest())

    def test_unified_self_watch_targets_have_safe_quote_contract(self):
        ident = self.store.tools.save_watch(dict(name='自选甲公司',symbol='AAA',currency='USD',provider='yahoo',
            asset_class='equity',strategy='direct',region='US',investment_style='dividend',
            target_prices=[dict(price=100,confirmed=True),dict(price=120,confirmed=False)],note='已保存的个人条件'))
        with self.store.db() as db:
            profile=dict(symbol='AAA',currency='USD',price=90,quote_date=stock()['quote']['date'],source='HTTP quote fixture')
            db.execute('INSERT INTO market_profiles VALUES(?,?,?,?,?,?)',('yahoo','AAA','USD',json.dumps(profile),profile['quote_date'],''))
            watches=[tuple(row) for row in db.execute('SELECT * FROM watchlist')]
        before=self.digest()
        status,_,body=self.request('/api/dividend-discovery?market=USD')
        self.assertEqual(status,200,body)
        row=next(row for row in body['items'] if row['symbol']=='AAA')
        self.assertEqual(row['watch']['id'],ident)
        self.assertEqual(row['target_status']['confirmed_target_price'],100)
        self.assertAlmostEqual(row['target_status']['price_distance'],-.1)
        self.assertEqual(row['target_status']['condition'],'reached')
        self.assertEqual(len(row['target_prices']),2)
        self.assertNotIn('history',row['watch_profile'])
        self.assertEqual(before,self.digest())
        with self.store.db() as db:self.assertEqual(watches,[tuple(row) for row in db.execute('SELECT * FROM watchlist')])

    def test_dividend_watch_only_writes_watch_and_immutable_screen(self):
        before = self.digest()
        status,_,result = self.request('/api/dividend-discovery/watch',{'symbol':'AAA','currency':'USD'})
        self.assertEqual(status,200,result)
        body = self.request('/api/watchlist')[2]
        own = next(w for w in body['items'] if w['id']==result['id'])
        self.assertEqual(own['dividend_screening_snapshot']['selected_symbol'],'AAA')
        self.assertEqual(before,self.digest())
        self.assertEqual(self.request('/api/dividend-discovery/watch',{'symbol':'BBB','currency':'USD'},
                                     headers={'Origin':'https://invalid.example.invalid'})[0],403)

    def test_dividend_refresh_uses_only_current_tenant(self):
        with patch('dividend_discovery.start_refresh',return_value={'ok':True,'running':True}) as run:
            status,_,body = self.request('/api/dividend-discovery/refresh',{'market':'USD'})
        self.assertEqual(status,202,body)
        run.assert_called_once_with(self.store,{'market':'USD'})

    def test_dividend_assets_and_unauthenticated_access(self):
        for path,mime in (('/dividend-discovery.js','text/javascript'),('/dividend-discovery.css','text/css')):
            status,headers,raw = self.request(path)
            self.assertEqual(status,200)
            self.assertTrue(headers['Content-Type'].startswith(mime))
        self.server.auth = PersonalAuth(self.root/'auth-dividend.sqlite3')
        for path in ('/api/dividend-discovery','/dividend-discovery.js','/dividend-discovery.css'):
            self.assertEqual(self.request(path)[0],401)
        for path in ('/api/dividend-discovery/refresh','/api/dividend-discovery/watch'):
            self.assertEqual(self.request(path,{'symbol':'AAA','currency':'USD'})[0],401)


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
