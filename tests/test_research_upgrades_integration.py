from tests import support
"""Authenticated upgrades use each tenant's cached evidence and immutable history.

Only loopback HTTP is used. Every external provider entry point is blocked.
"""
from contextlib import ExitStack
import copy
from datetime import date, timedelta
from html.parser import HTMLParser
import json
import unittest
from unittest.mock import patch

from portfolio_tools import now, today
from personal_auth import cookie_name
import earnings_changes
import portfolio_diversification
import stock_analysis
import thesis_reviews
from tests.test_stock_analysis import research
from tests import test_stock_analysis_http as http_fixture


def qualified_research(symbol, marker):
    at = date.fromisoformat(today())
    year = at.year-1
    if date(year+1, 3, 20) > at:
        year -= 1
    value = research(symbol, 'USD')
    reports = []
    for report_year, revenue, profit, cash in ((year, 1000, 100, 150), (year-1, 800, 40, 120)):
        row = dict(period_type='annual', period_start=f'{report_year}-01-01',
            period_end=f'{report_year}-12-31', published_at=f'{report_year+1}-03-20',
            currency='CNY', unit='currency_units', scope='consolidated',
            net_income_definition='total_net_income', source=marker,
            source_url=f'https://example.invalid/{symbol}/filing/{report_year}',
            revenue=revenue, net_income=profit, operating_cash_flow=cash,
            capital_expenditure=-20, capital_expenditure_convention='cash_flow_signed')
        row['field_evidence'] = {key: dict(row, value=row[key]) for key in
            ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure')}
        reports.append(row)
    value.update(financials=dict(reports=reports, source=marker,
                               source_url=reports[0]['source_url'], currency='CNY'),
                 company=dict(name=marker, sector='Industrials', industry='Industrial Machinery',
                              as_of=(at-timedelta(days=1)).isoformat(), source=marker,
                              source_url=f'https://example.invalid/{symbol}/company', metrics={}),
                 quote=dict(price=123, date=today(), currency='USD', source=marker,
                            source_url=f'https://example.invalid/{symbol}/quote', price_basis='raw'),
                 events=[dict(id=marker+'-notice', symbol=symbol, currency='USD',
                     kind='announcement_index', title=marker+' NOTICE', source=marker,
                     date=(at-timedelta(days=1)).isoformat(),
                     url=f'https://example.invalid/{symbol}/notice',
                     original_url=f'https://example.invalid/{symbol}/notice.pdf', original_verified=False)])
    return value


class ResearchUpgradesIntegrationTests(unittest.TestCase):
    stock = staticmethod(http_fixture.StockAnalysisHTTPTests.stock)
    watch = staticmethod(http_fixture.StockAnalysisHTTPTests.watch)
    request = http_fixture.StockAnalysisHTTPTests.request

    def setUp(self):
        self.guards = ExitStack()
        self.addCleanup(self.guards.close)
        self.providers = []
        for target in ('urllib.request.urlopen', 'app.fetch_json', 'connectors.Integrations.quote',
                       'stock_research_data.fetch_research', 'a_share_research.fetch_research',
                       'native_stock_research.fetch_research', 'tencent_market._fetch'):
            self.providers.append(self.guards.enter_context(patch(target,
                side_effect=AssertionError('external provider access forbidden in integration test'))))
        self.guards.enter_context(patch('fund_holdings_cache.load_all', return_value={}))
        self.guards.enter_context(patch('fund_holdings_cache.status', return_value={'running': False}))
        http_fixture.StockAnalysisHTTPTests.setUp(self)
        self.raw = qualified_research('ORBT', 'ALICE_ONLY_EVIDENCE')
        self.owner_raw = qualified_research('AAPL', 'OWNER_PRIVATE_EVIDENCE')
        self.put_cache(self.own, self.raw)
        self.put_cache(self.owner, self.owner_raw)
        for store, symbol, reason in ((self.own, 'ORBT', 'ALICE_ORIGINAL_REASON'),
                                      (self.owner, 'AAPL', 'OWNER_PRIVATE_REASON')):
            with store.db() as db:
                db.execute('INSERT OR REPLACE INTO stock_research_notes VALUES(?,?,?,?,?,?)',
                    (symbol, 'USD', reason, '', '{}', now()))

    def tearDown(self):
        http_fixture.StockAnalysisHTTPTests.tearDown(self)

    @staticmethod
    def put_cache(store, value):
        with store.db() as db:
            db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',
                (value['symbol'], value['currency'], json.dumps(value, ensure_ascii=False), now(), ''))

    @staticmethod
    def rows(store):
        with store.db() as db:
            tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' "
                                                  "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
            return {table: [tuple(row) for row in db.execute('SELECT * FROM '+table+' ORDER BY rowid')]
                    for table in tables}

    @staticmethod
    def reports(store):
        with store.db() as db:
            return [json.loads(row['data']) for row in db.execute(
                'SELECT data FROM stock_research_reports WHERE subject_key=? ORDER BY rowid', ('ORBT|USD',))]

    def owner_cookie(self):
        token = self.auth.login('owner', support.PASSWORD, self.origin)
        return cookie_name(self.origin)+'='+token

    def selected(self):
        status, _, body = self.request('/api/stock-analysis?symbol=ORBT&currency=USD')
        self.assertEqual(status, 200, body)
        return body['items'][0]

    def payload(self, **changes):
        event = next(item for item in thesis_reviews.evidence_options(self.raw)
                     if item['kind'] == 'announcement_index')
        value = dict(symbol='ORBT', currency='USD', status='needs_review',
                     note='ALICE_MANUAL_REVIEW: 我核对了这条公告索引，原文尚待确认。',
                     evidence_ids=[event['id']])
        value.update(changes)
        return value

    def assert_no_external_requests(self):
        for provider in self.providers:
            provider.assert_not_called()

    def test_state_get_is_read_only_and_risk_receives_current_tenant_cache_only(self):
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        actual = portfolio_diversification.build
        with patch('portfolio_diversification.build', wraps=actual) as risk, \
                patch('fund_holdings_cache.start_refresh') as fund_start, \
                patch('stock_analysis.start_refresh') as research_start:
            status, headers, body = self.request('/api/state?tenant='+self.primary_id)
        self.assertEqual(status, 200, body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn('portfolio_risk', body)
        self.assertIn(body['portfolio_risk']['status'], ('available', 'partial', 'missing'))
        self.assertIn('concentration', body['portfolio_risk'])
        self.assertIn('sectors', body['portfolio_risk'])
        self.assertTrue(risk.called)
        for call in risk.call_args_list:
            self.assertEqual(set(call.kwargs['research']), {('ORBT', 'USD')})
            self.assertNotIn(('AAPL', 'USD'), call.kwargs['research'])
        self.assertNotIn('OWNER_PRIVATE_EVIDENCE', json.dumps(body))
        fund_start.assert_not_called(); research_start.assert_not_called()
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()

    def test_stock_get_exposes_earnings_and_exact_raw_review_ids_without_writing(self):
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        with patch('stock_analysis.start_refresh') as start:
            item = self.selected()
        self.assertIn('earnings_review', item)
        comparisons = {row['metric']: row for row in item['earnings_review']['comparisons']}
        self.assertEqual(comparisons['revenue']['growth_pct'], 25)
        self.assertEqual(comparisons['net_margin']['change_pp'], 5)
        self.assertEqual(item['review_evidence'], thesis_reviews.evidence_options(self.raw))
        self.assertEqual(item['manual_reviews'], [])
        self.assertEqual(item['thesis']['text'], 'ALICE_ORIGINAL_REASON')
        self.assertNotIn('OWNER_PRIVATE', json.dumps(item))
        start.assert_not_called()
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()

    def test_same_origin_manual_review_persists_only_frozen_user_record(self):
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        status, headers, body = self.request('/api/stock-analysis/review', self.payload(status='supported'))
        self.assertEqual(status, 200, body)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        review = body['review']
        self.assertEqual(review['status'], 'supported')
        self.assertEqual(review['original_reason'], 'ALICE_ORIGINAL_REASON')
        self.assertEqual(review['judgment_source'], 'user')
        self.assertFalse(review['evidence'][0]['original_verified'])
        self.assertEqual(body['item']['manual_reviews'][0]['id'], review['id'])
        self.assertEqual(body['item']['thesis']['text'], 'ALICE_ORIGINAL_REASON')
        after = self.rows(self.own)
        self.assertEqual({key for key in before if before[key] != after[key]}, {'stock_thesis_reviews'})
        self.assertEqual(self.rows(self.owner), owner_before)
        status, _, owner = self.request(headers={'Cookie': self.owner_cookie()})
        self.assertEqual(status, 200, owner)
        self.assertNotIn('ALICE_MANUAL_REVIEW', json.dumps(owner))
        self.assertNotIn(review['id'], json.dumps(owner))
        self.assert_no_external_requests()

    def test_review_rejects_forgery_wrong_market_cross_tenant_and_origin(self):
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        owner_id = thesis_reviews.evidence_options(self.owner_raw)[0]['id']
        invalid = [self.payload(evidence_ids=['ev_forged']), self.payload(currency='CNY'),
                   self.payload(evidence_ids=[owner_id]), self.payload(symbol='AAPL', evidence_ids=[owner_id]),
                   self.payload(user_id=self.primary_id), self.payload(status='buy')]
        for payload in invalid:
            status, _, body = self.request('/api/stock-analysis/review', payload)
            self.assertEqual(status, 400, (payload, body))
        self.assertEqual(self.request('/api/stock-analysis/review', self.payload(),
                         headers={'Origin': 'https://invalid.example.invalid'})[0], 403)
        self.assertEqual(self.request('/api/stock-analysis/review', self.payload(), authenticated=False)[0], 401)
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()

    def test_only_explicit_authenticated_post_dispatches_public_holdings_refresh(self):
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        with patch('fund_holdings_cache.start_refresh', return_value={'ok': True, 'running': True}) as start:
            self.assertEqual(self.request('/api/state')[0], 200)
            self.assertEqual(self.request('/api/portfolio-risk/refresh')[0], 404)
            start.assert_not_called()
            self.assertEqual(self.request('/api/portfolio-risk/refresh', {}, authenticated=False)[0], 401)
            self.assertEqual(self.request('/api/portfolio-risk/refresh', {},
                             headers={'Origin': 'https://invalid.example.invalid'})[0], 403)
            start.assert_not_called()
            status, _, body = self.request('/api/portfolio-risk/refresh', {})
            self.assertEqual(status, 202, body)
            start.assert_called_once_with(self.own)
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()

    def test_unchanged_refresh_and_changed_earnings_clock_do_not_append_reports_forever(self):
        original_start = stock_analysis.start_refresh
        current = date.fromisoformat(today())
        with patch('stock_research_data.fetch_research', side_effect=lambda *a, **k: copy.deepcopy(self.raw)) as fetch, \
                patch('stock_analysis.start_refresh', side_effect=lambda store, data: original_start(store, data, background=False)):
            status, _, body = self.request('/api/stock-analysis/refresh', {'symbol': 'ORBT', 'currency': 'USD'})
            self.assertEqual(status, 202, body)
            self.assertEqual(len(self.reports(self.own)), 1)
            first = copy.deepcopy(self.reports(self.own)[0])
            for offset in (1, 2):
                with patch('earnings_changes._at', return_value=current+timedelta(days=offset)):
                    status, _, body = self.request('/api/stock-analysis/refresh', {'symbol': 'ORBT', 'currency': 'USD'})
                    self.assertEqual(status, 202, body)
                self.assertEqual(len(self.reports(self.own)), 1)
            self.assertEqual(fetch.call_count, 3)
        self.assertEqual(self.reports(self.own)[0], first)
        self.assertEqual(first['earnings_review']['version'], earnings_changes.VERSION)
        self.assertEqual(first['earnings_review']['as_of'], today())
        history = self.selected()['history']
        self.assertEqual(history[0]['earnings_review'], first['earnings_review'])
        self.assert_no_external_requests()

    def test_changed_financial_inputs_create_new_snapshot_and_leave_old_earnings_frozen(self):
        original_start = stock_analysis.start_refresh
        fresh = copy.deepcopy(self.raw)
        row = fresh['financials']['reports'][0]
        row['revenue'] = 1200; row['field_evidence']['revenue']['value'] = 1200
        with patch('stock_research_data.fetch_research', side_effect=[copy.deepcopy(self.raw), fresh]), \
                patch('stock_analysis.start_refresh', side_effect=lambda store, data: original_start(store, data, background=False)):
            for _ in range(2):
                status, _, body = self.request('/api/stock-analysis/refresh', {'symbol': 'ORBT', 'currency': 'USD'})
                self.assertEqual(status, 202, body)
        snapshots = self.reports(self.own)
        self.assertEqual(len(snapshots), 2)
        growth = lambda item: next(row['growth_pct'] for row in item['earnings_review']['comparisons'] if row['metric'] == 'revenue')
        self.assertEqual(growth(snapshots[0]), 25)
        self.assertEqual(growth(snapshots[1]), 50)
        self.assertEqual(snapshots[0]['financials']['reports'][0]['revenue'], 1000)
        self.assertEqual(snapshots[1]['financials']['reports'][0]['revenue'], 1200)
        self.assert_no_external_requests()

    def test_served_startup_document_and_all_script_stylesheet_routes_load_with_authentication(self):
        class Assets(HTMLParser):
            def __init__(self):
                super().__init__()
                self.items = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'script' and attrs.get('src'):
                    self.items.append((attrs['src'], 'javascript'))
                if tag == 'link' and attrs.get('rel') == 'stylesheet' and attrs.get('href'):
                    self.items.append((attrs['href'], 'css'))

        before, owner_before = self.rows(self.own), self.rows(self.owner)
        status, headers, document = self.request('/')
        self.assertEqual(status, 200, document)
        self.assertTrue(headers['Content-Type'].startswith('text/html'))
        parser = Assets(); parser.feed(document.decode('utf-8'))
        paths = {path for path, _ in parser.items}
        self.assertIn('/research-upgrades.js', paths)
        self.assertIn('/research-upgrades.css', paths)
        self.assertIn('/app.js', paths)
        for path, kind in parser.items:
            with self.subTest(path=path):
                self.assertTrue(path.startswith('/') and not path.startswith('//'))
                asset_status, asset_headers, body = self.request(path)
                self.assertEqual(asset_status, 200, body)
                self.assertIn(kind, asset_headers['Content-Type'])
                self.assertIsInstance(body, bytes)
                self.assertTrue(body.strip())
        for path in ('/research-upgrades.js', '/research-upgrades.css'):
            with self.subTest(anonymous=path):
                asset_status, _, body = self.request(path, authenticated=False)
                self.assertEqual(asset_status, 401, body)
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()

    def test_export_contains_only_own_frozen_manual_review_with_original_reason_and_evidence(self):
        status, _, body = self.request('/api/stock-analysis/review', self.payload(status='supported'))
        self.assertEqual(status, 200, body)
        own_review = copy.deepcopy(body['review'])
        owner_payload = dict(symbol='AAPL', currency='USD', status='insufficient',
            note='OWNER_PRIVATE_MANUAL_REVIEW',
            evidence_ids=[thesis_reviews.evidence_options(self.owner_raw)[0]['id']])
        owner_cookie = self.owner_cookie()
        status, _, owner_saved = self.request('/api/stock-analysis/review', owner_payload,
                                              headers={'Cookie': owner_cookie})
        self.assertEqual(status, 200, owner_saved)
        with self.own.db() as db:
            db.execute('UPDATE stock_research_notes SET thesis=? WHERE symbol=? AND currency=?',
                       ('ALICE_CHANGED_REASON', 'ORBT', 'USD'))
        newer = copy.deepcopy(self.raw)
        newer['events'][0].update(title='ALICE_CHANGED_CURRENT_EVIDENCE', original_verified=True)
        self.put_cache(self.own, newer)
        before, owner_before = self.rows(self.own), self.rows(self.owner)
        status, headers, exported = self.request('/api/export?tenant='+self.primary_id)
        self.assertEqual(status, 200, exported)
        self.assertIn('attachment', headers['Content-Disposition'])
        self.assertEqual(headers['Cache-Control'], 'no-store')
        self.assertIn('stock_thesis_reviews', exported['data'])
        records = exported['data']['stock_thesis_reviews']
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['id'], own_review['id'])
        frozen = json.loads(records[0]['data'])
        self.assertEqual(frozen['original_reason'], 'ALICE_ORIGINAL_REASON')
        self.assertEqual(frozen['evidence'], own_review['evidence'])
        self.assertFalse(frozen['evidence'][0]['original_verified'])
        self.assertNotIn('OWNER_PRIVATE', json.dumps(exported))
        status, _, owner_export = self.request('/api/export', headers={'Cookie': owner_cookie})
        self.assertEqual(status, 200, owner_export)
        owner_records = owner_export['data']['stock_thesis_reviews']
        self.assertEqual(len(owner_records), 1)
        self.assertEqual(owner_records[0]['id'], owner_saved['review']['id'])
        self.assertNotIn('ALICE_MANUAL_REVIEW', json.dumps(owner_export))
        self.assertNotIn(own_review['id'], json.dumps(owner_export))
        self.assertEqual(self.request('/api/export', authenticated=False)[0], 401)
        self.assertEqual(self.rows(self.own), before)
        self.assertEqual(self.rows(self.owner), owner_before)
        self.assert_no_external_requests()


if __name__ == '__main__':
    unittest.main()

def setUpModule():
    import unittest
    from unittest.mock import patch
    import runtime_policy
    adapters=patch.object(runtime_policy,'_enabled',runtime_policy.LOCAL | runtime_policy.EXTERNAL)
    adapters.start()
    unittest.addModuleCleanup(adapters.stop)
