"""Public backup routing and accounting isolation; no live providers or accounts."""
import copy
from datetime import date, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import Store, today
import stock_analysis
import stock_research_data
import research_source_status
from tests.test_stock_research_data import chart


SYMBOL = '600900.SS'


def market():
    day = today()
    prior = (date.fromisoformat(day)-timedelta(days=3)).isoformat()
    meta = dict(source='腾讯公开行情', source_url='https://web.ifzq.gtimg.cn/appstock/app/fqkline/get',
                as_of=day, fetched_at=day+'T09:00:00+08:00')
    return dict(symbol=SYMBOL, currency='CNY', quote=dict(price=30, date=day,
        source='腾讯公开行情', source_url='https://qt.gtimg.cn/q=sh600900'),
        raw_history=[dict(date=prior, raw_close=60), dict(date=day, raw_close=30)],
        raw_history_meta=meta, source_attempts=[], errors=[])


def disclosure():
    event = dict(id='cninfo-fixture', symbol=SYMBOL, date=today(), title='合成年度公告',
        kind='announcement', source='巨潮公告元数据', url='https://www.cninfo.com.cn/new/disclosure/detail?annoId=123',
        document_url='https://static.cninfo.com.cn/finalpage/2026-11-01/123.PDF',
        original_verified=False, original_link_available=True)
    return dict(symbol=SYMBOL, currency='CNY', security_type='EQUITY', events=[event],
                source_attempts=[], errors=[])


def unavailable(_):
    raise OSError('isolated upstream unavailable')


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name)/'assets.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', ('CNY', 1, today(), 'isolated fixture', ''))

    def tearDown(self):
        self.tmp.cleanup()

    def test_public_quote_success_does_not_query_backup(self):
        expected = (31, today(), 'CNY', 'primary')
        with patch('tencent_market.fetch_quote') as backup:
            self.assertEqual(self.store.integrations.quote('stock', SYMBOL, lambda _: expected), expected)
        backup.assert_not_called()

    def test_failed_public_quote_uses_checked_backup_and_short_cache(self):
        from datetime import datetime
        from app import TZ
        from connectors import mainland_session
        stamp = datetime.now(TZ)
        row = dict(market()['quote'], date=stamp.date().isoformat(), timestamp=stamp.isoformat())
        with patch('tencent_market.fetch_quote', return_value=row) as backup:
            first = self.store.integrations.quote('stock', SYMBOL, unavailable)
            second = self.store.integrations.quote('stock', SYMBOL, unavailable)
        self.assertEqual(first, (30, mainland_session(stamp).isoformat(), 'CNY', '腾讯公开行情'))
        self.assertEqual(first, second)
        self.assertEqual(backup.call_count, 1)

    def test_backup_never_replaces_funds_other_markets_or_authorized_broker_error(self):
        with patch('tencent_market.fetch_quote') as backup:
            for kind, symbol in [('fund', '110011'), ('stock', 'ORBT'), ('stock', '0941.HK'),
                                 ('stock', '510300.SS'), ('stock', '000001.SS')]:
                with self.subTest(symbol=symbol), self.assertRaises(OSError):
                    self.store.integrations.quote(kind, symbol, unavailable)
            with self.store.db() as db:
                self.store.put_setting(db, 'stock_source', 'futu')
            with patch.object(self.store.integrations, 'futu_snapshot', side_effect=ValueError('permission denied')):
                with self.assertRaisesRegex(ValueError, 'permission denied'):
                    self.store.integrations.quote('stock', SYMBOL, unavailable)
        backup.assert_not_called()

    def test_raw_backup_cannot_produce_adjusted_returns_or_drawdown(self):
        p = stock_analysis._price(market(), {})
        self.assertEqual(p['value'], 30)
        self.assertEqual(p['source'], '腾讯公开行情')
        self.assertEqual(p['history'], [])
        self.assertEqual(len(p['raw_history']), 2)
        for key in ('change_1d', 'return_30d', 'return_1y', 'drawdown', 'ma200'):
            self.assertIsNone(p[key], key)
        status = research_source_status.build(market(), price=p, financials={}, company={}, events=[])[0]
        self.assertEqual(status['status'], 'partial')
        self.assertIn('未复权', status['reason'])

    def test_quote_does_not_rebase_existing_adjusted_series(self):
        data = market()
        data.update(history=[dict(date=today(), close=100, adjusted_close=100, raw_close=29)],
                    source='existing adjusted source')
        profile = dict(price=31, quote_date=today(), source='authorized primary')
        p = stock_analysis._price(data, profile)
        self.assertEqual(p['value'], 31, 'same-day primary quote retains ownership')
        self.assertEqual(p['history'][0]['close'], 100)
        self.assertEqual(p['raw_history'][-1]['close'], 30)

    def test_injected_readers_do_not_accidentally_open_new_network_sources(self):
        with patch('tencent_market.fetch_market') as quotes, patch('cninfo_research.fetch_research') as notices:
            result = stock_research_data.fetch_research(SYMBOL, 'CNY', unavailable)
        quotes.assert_not_called(); notices.assert_not_called()
        self.assertFalse(result['coverage']['history'])

    def test_backup_and_disclosure_fill_distinct_fields_with_missing_yahoo(self):
        with patch('tencent_market.fetch_market', return_value=market()), \
             patch('cninfo_research.fetch_research', return_value=disclosure()):
            result = stock_research_data.fetch_research(SYMBOL, 'CNY', unavailable,
                        market_fetcher=Mock(), cninfo_fetcher=Mock())
        self.assertFalse(result['coverage']['history'])
        self.assertEqual(result['history'], [])
        self.assertEqual(result['quote']['price'], 30)
        self.assertEqual(result['raw_history'][-1]['raw_close'], 30)
        self.assertFalse(result['events'][0]['original_verified'])
        status = research_source_status.build(result, price=stock_analysis._price(result, {}),
                    financials={}, company={}, events=result['events'])[-1]
        self.assertEqual(status['status'], 'partial')
        self.assertIn('原文内容', status['reason'])

    def test_optional_backup_failure_cannot_discard_successful_adjusted_history(self):
        def source(url):
            if '/chart/' in url:
                return chart(SYMBOL, 'CNY')
            raise OSError('isolated other modules unavailable')
        with patch('tencent_market.fetch_market', side_effect=ValueError('bad backup identity')):
            result = stock_research_data.fetch_research(SYMBOL, 'CNY', source, market_fetcher=Mock())
        self.assertTrue(result['coverage']['history'])
        self.assertEqual(result['history'][0]['adjusted_close'], 90)
        self.assertTrue(any('bad backup identity' in e for e in result['errors']))

    def test_research_refresh_retains_backup_dates_and_leaves_assets_unchanged(self):
        with self.store.db() as db:
            self.store.put_setting(db, 'auto_sync', False)
            account = self.store.account(db, 'isolated A-share account', 'CNY')
        self.store.save_position(dict(account_id=account, name='合成电力', symbol=SYMBOL,
            quote_symbol=SYMBOL, currency='CNY', asset_class='equity', strategy='direct',
            provider='yahoo', quantity=10, price=29, quote_date=today()))
        sample = dict(market(), company={}, financials={'reports': []}, history=[],
                      events=disclosure()['events'], errors=[], security_type='EQUITY')
        sample['symbol'] = SYMBOL
        def digest():
            with self.store.db() as db:
                return {name: [tuple(r) for r in db.execute('SELECT * FROM '+name)] for name in
                        ('positions', 'ledger', 'accounts', 'snapshots', 'monthly_archives', 'dividend_events')}
        before = digest()
        with patch('stock_research_data.fetch_research', return_value=copy.deepcopy(sample)):
            stock_analysis.start_refresh(self.store, background=False)
        with patch('stock_research_data.fetch_research', return_value=dict(sample, quote={}, raw_history=[], raw_history_meta={})):
            stock_analysis.start_refresh(self.store, background=False)
        with self.store.db() as db:
            retained = json.loads(db.execute('SELECT data FROM stock_research_cache').fetchone()[0])
        self.assertEqual(retained['quote']['date'], today())
        self.assertEqual(retained['raw_history_meta']['fetched_at'], sample['raw_history_meta']['fetched_at'])
        self.assertEqual(before, digest())


if __name__ == '__main__':
    unittest.main()
