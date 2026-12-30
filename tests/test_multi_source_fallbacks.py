"""Synthetic unit tests for unified retry-with-backoff and multi-source cloud fallbacks."""
import secrets
SYNTHETIC_VALUE_1=secrets.token_urlsafe(24)
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import app
import connectors
import dividend_public_cache as public
import free_market_sources as fms
import portfolio_tools
import stock_analysis
import stock_research_data
import tencent_market


class FixedClock(datetime):
    at = datetime(2026, 12, 29, 18, 0, tzinfo=app.TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz)


def _qt_line(ticker, name, price, stamp, pe='18.5', field46='3.2', *, code=None, unit=''):
    parts = [''] * 55
    parts[0] = '1'
    parts[1] = name
    parts[2] = ticker[2:] if code is None else code
    parts[3] = str(price)
    parts[30] = stamp
    parts[35] = unit
    parts[39] = str(pe)
    parts[46] = str(field46)
    return f'v_{ticker}="' + '~'.join(parts) + '";'


def _kline_payload(ticker, rows, key='qfqday'):
    return json.dumps({'code': 0, 'msg': '', 'data': {ticker: {key: rows}}})


class MultiSourceFallbackTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        FixedClock.at = datetime(2026, 12, 29, 18, 0, tzinfo=app.TZ)
        for mod in (app, connectors, public, portfolio_tools, stock_research_data, stock_analysis, fms, tencent_market):
            self.stack.enter_context(patch.object(mod, 'datetime', FixedClock))
        self.stack.enter_context(patch.object(public, 'DEFAULT_ROOT', self.root / 'public'))
        self.stack.enter_context(patch.object(app, 'YAHOO_DIRECT_ENABLED', False))
        self.stack.enter_context(patch.object(stock_research_data, 'YAHOO_DIRECT_ENABLED', False))
        self.stack.enter_context(patch.object(fms.time, 'sleep'))
        self.stack.enter_context(patch.object(connectors.time, 'sleep'))
        self.store = app.Store(self.root / 'synthetic.db', seed=False)
        with self.store.db() as db:
            db.executemany(
                "INSERT INTO fx VALUES(?,?,?,'合成汇率','')",
                [(c, r, '2026-12-29') for c, r in [('CNY', 1.0), ('USD', 7.0), ('HKD', 0.9)]],
            )
        self.manager = self.store.integrations
        self.manager.save('hithink', {'api_key': SYNTHETIC_VALUE_1})
        self.manager.sources({'stock_source': 'hithink', 'fund_source': 'hithink'})

    # 1) Retry mechanism: primary fails on attempt 1, succeeds on retry attempt 2; auth/404 never retried.
    def test_retry_with_backoff_retries_transient_and_skips_auth_or_404(self):
        sleeps = []
        attempts = {'n': 0}

        def flaky():
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise HTTPError('https://qt.gtimg.cn/q=sh600900', 503, 'Unavailable', {}, None)
            return 'ok'

        self.assertEqual(fms.retry_with_backoff(flaky, sleep=sleeps.append), 'ok')
        self.assertEqual(attempts['n'], 2)
        self.assertEqual(sleeps, [0.3])

        # 403 / 401 / 404 / daily_limited must NOT be retried.
        for non_retryable in (
            HTTPError('https://example.invalid', 401, 'Unauthorized', {}, None),
            HTTPError('https://example.invalid', 403, 'Forbidden', {}, None),
            HTTPError('https://example.invalid', 404, 'Not Found', {}, None),
            connectors.ConnectorHTTPError('quota', 429, {'code': 4001, 'message': 'daily_limited'}),
        ):
            calls = {'n': 0}

            def fail_once(err=non_retryable):
                calls['n'] += 1
                raise err

            with self.subTest(err=type(non_retryable).__name__), self.assertRaises(Exception):
                fms.retry_with_backoff(fail_once, sleep=lambda _: self.fail('must not retry'))
            self.assertEqual(calls['n'], 1)

    # 2) Primary exhausts retries -> automatically switches to secondary source and succeeds.
    def test_primary_failure_switches_to_secondary_for_a_hk_us_quotes_and_a_valuations(self):
        # A-share ETF (510300.SS): HiThink fails after retries -> falls back to Tencent multi-market quote.
        etf_line = _qt_line('sh510300', '沪深300ETF', '4.18', '20261229150000', pe='', field46='')
        with patch('connectors.request_json', side_effect=connectors.ConnectorTransientError('timeout')) as ht_req, \
                patch.object(fms, '_http_get', return_value=etf_line.encode('gb18030')) as tq_http:
            q = self.manager.quote('stock', '510300.SS', lambda _: (_ for _ in ()).throw(AssertionError('no yahoo')))
        self.assertEqual(q[:3], (4.18, '2026-12-29', 'CNY'))
        self.assertGreaterEqual(ht_req.call_count, 3)  # primary retried before fallback
        tq_http.assert_called_once()

        # A-share PE/PB valuation: HiThink valuation fails -> falls back to Tencent PE/PB.
        ts_ms = int(FixedClock.at.timestamp() * 1000)
        a_line = _qt_line('sh600900', '合成电力', '29.50', '20261229150000', pe='19.2', field46='3.45')

        def ht_price_only(url, **kw):
            if '/prices/snapshot' in url:
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600900.SH', 'last_price': 29.5}]}}
            raise connectors.ConnectorTransientError('valuation endpoint down')

        with patch('connectors.request_json', side_effect=ht_price_only), \
                patch.object(fms, '_http_get', return_value=a_line.encode('gb18030')):
            prof = self.manager.profile('600900.SS', lambda _: None)
        self.assertEqual(prof['price'], 29.5)
        self.assertEqual(prof['pe_ttm'], 19.2)
        self.assertEqual(prof['pb'], 3.45)

        # HK & US quotes via yahoo_quote when Yahoo direct is disabled -> Tencent qt.gtimg.cn!
        hk_line = _qt_line('hk09990', '星环虚构公司-W', '142.5', '2026/12/29 16:08:00', pe='16.3', field46='ORBT-W')
        us_line = _qt_line('usVOO', '标普500ETF', '548.2', '2026-12-28 16:00:00', pe='24.1', field46='VANGUARD S&P 500')

        def multi_qt(url, **kw):
            if 'hk09990' in url:
                return hk_line.encode('gb18030')
            if 'usVOO' in url:
                return us_line.encode('gb18030')
            raise AssertionError(url)

        with patch.object(fms, '_http_get', side_effect=multi_qt):
            hk_q = app.yahoo_quote('9990.HK')
            us_q = app.yahoo_quote('VOO')
        self.assertEqual(hk_q[:3], (142.5, '2026-12-29', 'HKD'))
        self.assertEqual(us_q[:3], (548.2, '2026-12-28', 'USD'))

    def test_tencent_checks_requested_listing_and_inner_code_before_pricing(self):
        for symbol, curr, ticker, wrong in (
            ('600519.SS', 'CNY', 'sh600519', '601398'),
            ('159919.SZ', 'CNY', 'sz159919', '510300'),
            ('0700.HK', 'HKD', 'hk00700', '09990'),
            ('BRK-B', 'USD', 'usBRK-B', 'BRK-A'),
        ):
            with self.subTest(symbol=symbol):
                line = _qt_line(ticker, '合成', '31.25', '20261228150000')
                self.assertEqual(fms.fetch_tencent_quote(symbol, curr, fetcher=lambda _: line)['price'], 31.25)
                for bad in (line.replace('~' + ticker[2:] + '~', '~' + wrong + '~'),
                            line.replace('~' + ticker[2:] + '~', '~~'),
                            line.replace('v_' + ticker, 'v_' + ('sh' if ticker[:2] != 'sh' else 'sz') + ticker[2:])):
                    with self.assertRaises(ValueError):
                        fms.fetch_tencent_quote(symbol, curr, fetcher=lambda _: bad)
        for symbol, curr in (('US.600519.SS', 'CNY'), ('HK.00700', 'USD'), ('600519.SZ', 'CNY')):
            with self.subTest(request=symbol), self.assertRaises(ValueError):
                fms.fetch_tencent_quote(symbol, curr, fetcher=lambda _: self.fail('conflicting request sent'))

    def test_full_sync_recovers_us_profiles_with_exchange_qualified_inner_codes(self):
        FixedClock.at = datetime(2026, 12, 30, 12, 38, tzinfo=app.TZ)
        listings = {'VOO': 'AM', 'QQQM': 'OQ', 'GOOG': 'OQ', 'NVDA': 'OQ', 'BOXX': 'AM'}
        slot = app.today() + '/morning'
        brokers = {}
        for symbol in listings:
            self.store.tools.save_watch(dict(name=symbol, symbol=symbol, currency='USD', provider='yahoo',
                                             asset_class='equity', strategy='direct'))
            brokers[connectors.stock_symbol_key(symbol, 'USD')] = dict(
                provider='snaptrade', is_current=True, age_days=1, tier=40,
                quote_date='2026-12-29', currency='USD', price=20)
        with self.store.db() as db:
            self.store.put_setting(db, 'daily_update_attempt', slot)
            self.store.put_setting(db, 'daily_update_status', dict(slot=slot, outcome='partial',
                                   profile_error=True, errors=['产品资料失败']))
            db.executemany("INSERT INTO market_profiles VALUES('yahoo',?,'USD','{}',?,'腾讯报价字段或证券身份不匹配')",
                           [(s, FixedClock.at.isoformat()) for s in listings])

        def reply(url, **kwargs):
            symbol = url.removeprefix(fms.TENCENT_QUOTE_BASE + 'us')
            return _qt_line('us'+symbol, '合成', '31.25', '2026-12-29 16:00:01',
                            code=symbol+'.'+listings[symbol], unit='USD', field46='Example').encode('gb18030')

        with patch.object(self.manager, 'verified_broker_stock_quotes', return_value=(brokers, {})), \
                patch.object(fms, '_http_get', side_effect=reply), \
                patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD': 7, 'HKD': .9}, '合成')):
            profiles = [r for r in app.sync_quotes(self.store, True, True) if r.get('scope') == 'profile']
        self.assertEqual(len(profiles), 5)
        self.assertTrue(all(r['ok'] and r['quote_updated'] for r in profiles), profiles)
        with self.store.db() as db:
            for row in db.execute('SELECT data,error FROM market_profiles'):
                data = json.loads(row['data'])
                self.assertEqual((row['error'], data['quote_date'], data['price']), ('', '2026-12-29', 31.25))
            self.assertEqual(self.store.get_settings(db)['daily_update_status']['outcome'], 'success')

    def test_tencent_direct_and_batch_preserve_market_clock_and_mainland_only_pb(self):
        FixedClock.at = datetime(2026, 12, 30, 12, 38, tzinfo=app.TZ)
        samples = {
            '600900.SS': ('CNY', _qt_line('sh600900', '合成', 11, '20261230113700'), '2026-12-30T11:37:00+08:00', 3.2),
            '0700.HK': ('HKD', _qt_line('hk00700', '合成', 22, '2026/12/30 12:37:00'), '2026-12-30T12:37:00+08:00', None),
            'DEMO': ('USD', _qt_line('usDEMO', '合成', 33, '2026-12-29 16:00:01', code='DEMO.N', unit='USD'),
                     '2026-12-29T16:00:01-05:00', None),
        }
        batch = fms.fetch_tencent_quotes_batch(samples, fetcher=lambda _: '\n'.join(v[1] for v in samples.values()))
        self.assertEqual(set(batch), set(samples))
        for symbol, (curr, line, stamp, pb) in samples.items():
            direct = tencent_market.fetch_quote(symbol, curr, fetcher=lambda _: line)
            for row in (batch[symbol], direct):
                self.assertEqual((row['timestamp'], row['date'], row['pb']), (stamp, stamp[:10], pb))

    def test_tencent_rejects_forged_listing_or_wrong_us_currency(self):
        for code, unit in [('XVOO.AM', 'USD'), ('VOOX.OQ', 'USD'), ('VOO.AM.N', 'USD'),
                           ('VOO.FAKE', 'USD'), ('VOO', 'HKD'), ('VOO.AM', 'CNY')]:
            line = _qt_line('usVOO', '合成', 31, '2026-12-28 16:00:01', code=code, unit=unit)
            with self.subTest(code=code, unit=unit), self.assertRaises(ValueError):
                fms.fetch_tencent_quote('VOO', 'USD', fetcher=lambda _: line)
            self.assertFalse(fms.fetch_tencent_quotes_batch(['VOO'], fetcher=lambda _: line))
        for ticker in ('hk00700', 'sh600900'):
            with self.assertRaises(ValueError):
                tencent_market.quote_fields(_qt_line(ticker, '合成', 31, '20261228150000',
                                            code=ticker[2:]+'.AM'), ticker, minimum=35)

    def test_tencent_snapshot_age_uses_instants_including_us_daylight_saving(self):
        FixedClock.at = datetime(2026, 7, 15, 4, 0, tzinfo=app.TZ)
        for symbol, ticker, exact, future, old in (
                ('VOO', 'usVOO', '2026-07-04 16:00:00', '2026-07-14 16:00:01', '2026-07-04 15:59:59'),
                ('0700.HK', 'hk00700', '2026/07/05 04:00:00', '2026/07/15 04:00:01', '2026/07/05 03:59:59'),
                ('600900.SS', 'sh600900', '20260705040000', '20260715040001', '20260705035959')):
            def fetch(stamp):
                return fms.fetch_tencent_quote(symbol, fetcher=lambda _: _qt_line(ticker, '合成', 31, stamp))
            self.assertTrue(fetch(exact)['timestamp'].endswith('-04:00' if ticker.startswith('us') else '+08:00'))
            for stamp in (future, old, '2026-07-14', '2026-07-14 25:00:00'):
                with self.subTest(symbol=symbol, stamp=stamp), self.assertRaises(ValueError):
                    fetch(stamp)

    def test_tencent_batch_conflict_is_local_to_listing(self):
        a = _qt_line('sh600519', '合成', '31.25', '20261229150000')
        conflict = a.replace('~600519~', '~601398~')
        hk = _qt_line('hk00700', '合成', '418', '2026/12/29 16:00:00')
        for lines in ((conflict, hk), (a, conflict, hk), (conflict, a, hk)):
            with self.subTest(count=len(lines)):
                result = fms.fetch_tencent_quotes_batch(['600519.SS', '0700.HK'], fetcher=lambda _: '\n'.join(lines))
                self.assertEqual(set(result), {'0700.HK'})
                self.assertEqual(result['0700.HK']['price'], 418)

    def test_tencent_conflict_retains_mark_then_accepts_verified_backup(self):
        with self.store.db() as db:
            self.store.put_setting(db, 'stock_source', 'yahoo')
            aid = self.store.account(db, '合成', 'CNY')
            self.store.insert_position(db, dict(
                account_id=aid, name='合成', symbol='600519.SS', quote_symbol='600519.SS',
                currency='CNY', quantity=10, price=20, cost_basis=190, asset_class='equity',
                strategy='direct', region='CN', provider='yahoo', quote_date='2026-12-28', quote_source='旧价'))
        quote = _qt_line('sh600519', '合成', '31.25', '20261229150000')
        bad = quote.replace('~600519~', '~601398~')
        for backup, price, day, failed in ((bad, 20, '2026-12-28', True),
                                          (quote.replace('31.25', '22.5'), 22.5, '2026-12-29', False)):
            with patch.object(fms, '_http_get', return_value=bad), \
                    patch.object(tencent_market, '_fetch', return_value=backup), \
                    patch.object(fms, 'fetch_eastmoney_a_share_dividends', return_value=None), \
                    patch.object(app, 'fetch_fx_rates', return_value=(day, {'USD': 7., 'HKD': .9}, '合成')):
                app.sync_quotes(self.store, refresh_accounts=False, include_funds=False)
            with self.store.db() as db:
                row = db.execute('SELECT price,quote_date,quantity,cost_basis,sync_error FROM positions').fetchone()
                self.assertEqual(tuple(row[:4]), (price, day, 10, 190))
                self.assertEqual(bool(row['sync_error']), failed)
                self.assertEqual(db.execute('SELECT COUNT(*) FROM ledger').fetchone()[0], 0)
            self.assertEqual(self.store.overview()['total'], price * 10)

    # 3) Eastmoney A-share dividends: per-10-shares / 10, TTM sum, rejected progress excluded, future -> calendar.
    def test_eastmoney_a_share_dividends_divides_per_10_and_computes_ttm(self):
        em_payload = {
            'success': True,
            'result': {
                'data': [
                    {
                        'SECUCODE': '600900.SH', 'SECURITY_CODE': '600900',
                        'REPORT_DATE': '2025-12-31 00:00:00', 'EX_DIVIDEND_DATE': '2026-07-10 00:00:00',
                        'EQUITY_RECORD_DATE': '2026-07-09 00:00:00', 'IMPL_PLAN_PROFILE': '10派7.9元(含税)',
                        'PRETAX_BONUS_RMB': 7.9, 'ASSIGN_PROGRESS': '实施分配',
                    },
                    {
                        'SECUCODE': '600900.SH', 'SECURITY_CODE': '600900',
                        'REPORT_DATE': '2026-06-30 00:00:00', 'EX_DIVIDEND_DATE': '2026-11-15 00:00:00',
                        'EQUITY_RECORD_DATE': '2026-11-14 00:00:00', 'IMPL_PLAN_PROFILE': '10派2.1元(含税)',
                        'PRETAX_BONUS_RMB': 2.1, 'ASSIGN_PROGRESS': '实施分配',
                    },
                    {
                        # Older than 12 months -> in dividends history, excluded from TTM sum.
                        'SECUCODE': '600900.SH', 'SECURITY_CODE': '600900',
                        'REPORT_DATE': '2024-12-31 00:00:00', 'EX_DIVIDEND_DATE': '2025-07-10 00:00:00',
                        'EQUITY_RECORD_DATE': '2025-07-09 00:00:00', 'IMPL_PLAN_PROFILE': '10派8.2元(含税)',
                        'PRETAX_BONUS_RMB': 8.2, 'ASSIGN_PROGRESS': '实施分配',
                    },
                    {
                        # Cancelled / rejected -> must be ignored.
                        'SECUCODE': '600900.SH', 'SECURITY_CODE': '600900',
                        'REPORT_DATE': '2026-09-30 00:00:00', 'EX_DIVIDEND_DATE': '2026-12-01 00:00:00',
                        'EQUITY_RECORD_DATE': '2026-11-30 00:00:00', 'IMPL_PLAN_PROFILE': '10派5.0元',
                        'PRETAX_BONUS_RMB': 5.0, 'ASSIGN_PROGRESS': '停止实施',
                    },
                    {
                        # Future ex-dividend -> calendar only, NOT historical TTM.
                        'SECUCODE': '600900.SH', 'SECURITY_CODE': '600900',
                        'REPORT_DATE': '2026-12-31 00:00:00', 'EX_DIVIDEND_DATE': '2027-01-15 00:00:00',
                        'EQUITY_RECORD_DATE': '2027-01-14 00:00:00', 'IMPL_PLAN_PROFILE': '10派3.0元(预案)',
                        'PRETAX_BONUS_RMB': 3.0, 'ASSIGN_PROGRESS': '董事会预案',
                    },
                ],
            },
        }
        calls = {'n': 0}

        def flaky_em(url):
            calls['n'] += 1
            if calls['n'] == 1:
                raise TimeoutError('eastmoney hiccup')
            return em_payload

        div = fms.fetch_eastmoney_a_share_dividends('600900.SS', fetcher=flaky_em, as_of=date(2026, 12, 29))
        self.assertEqual(calls['n'], 2)
        self.assertTrue(div['history_complete'])
        self.assertAlmostEqual(div['ttm_dividend'], 1.00, places=6)  # 0.79 + 0.21
        self.assertEqual([d['amount_per_share'] for d in div['dividends']], [0.21, 0.79, 0.82])
        self.assertEqual(len(div['dividend_calendar']), 1)
        self.assertEqual(div['dividend_calendar'][0]['ex_date'], '2027-01-15')

    # 4) Tencent HK/US quote & kline parsing: US suffix fallback (.OQ/.N) and NO PB from HK/US parts[46]!
    def test_tencent_hk_us_quote_never_parses_english_name_as_pb_and_kline_tries_us_suffixes(self):
        # Even if parts[46] looks numeric or is an English name on HK/US, pb MUST stay None.
        hk_q = fms.fetch_tencent_quote(
            '0700.HK', 'HKD',
            fetcher=lambda _: _qt_line('hk00700', '腾讯控股', '418.0', '2026/12/29 16:00:00', pe='20.1', field46='TENCENT'),
            as_of=FixedClock.at,
        )
        self.assertEqual((hk_q['price'], hk_q['pe_ttm'], hk_q['pb']), (418.0, 20.1, None))

        us_q = fms.fetch_tencent_quote(
            'NVDA', 'USD',
            fetcher=lambda _: _qt_line('usNVDA', '英伟达', '137.5', '2026-12-28 16:00:00', pe='48.2', field46='999.9'),
            as_of=FixedClock.at,
        )
        self.assertEqual((us_q['price'], us_q['pe_ttm'], us_q['pb']), (137.5, 48.2, None))

        # US kline suffix priority: tries usNVDA.OQ first; skips stale 2011 bare data if encountered.
        tried = []

        def fake_kline(url):
            tried.append(url)
            if 'usNVDA.OQ' in url:
                return _kline_payload('usNVDA.OQ', [
                    ['2026-12-23', '134.0', '135.0', '136.0', '133.5', '900'],
                    ['2026-12-24', '135.0', '136.5', '137.0', '134.5', '1000'],
                    ['2026-12-28', '136.5', '137.5', '138.0', '136.0', '1200'],
                ], key='qfqday')
            if 'usNVDA' in url:
                return _kline_payload('usNVDA', [['2011-06-02', '10.0', '10.5', '11.0', '9.5', '100']], key='day')
            return json.dumps({'code': 0, 'msg': '', 'data': {}})

        rows, meta = fms.fetch_tencent_kline('NVDA', 'USD', fetcher=fake_kline, as_of=FixedClock.at)
        self.assertEqual(len(tried), 1)
        self.assertIn('usNVDA.OQ', tried[0])
        self.assertEqual(meta['ticker'], 'usNVDA.OQ')
        self.assertTrue(meta['is_qfq'])
        self.assertEqual([r['close'] for r in rows], [135.0, 136.5, 137.5])

        # Stale-bar guard: if .OQ returns a single stale 2011 row, continue to .N and pick fresh full series!
        orbt_tried = []

        def fake_orbt_kline(url):
            orbt_tried.append(url)
            if 'usORBT.OQ' in url:
                return _kline_payload('usORBT.OQ', [['2011-06-02', '10.0', '10.5', '11.0', '9.5', '100']], key='day')
            if 'usORBT.N' in url:
                return _kline_payload('usORBT.N', [
                    ['2026-12-23', '81.0', '82.0', '83.0', '80.5', '800'],
                    ['2026-12-24', '82.0', '83.0', '84.0', '81.5', '900'],
                    ['2026-12-28', '83.0', '84.5', '85.0', '82.5', '1100'],
                ], key='qfqday')
            return json.dumps({'code': 0, 'msg': '', 'data': {}})

        b_rows, b_meta = fms.fetch_tencent_kline('ORBT', 'USD', fetcher=fake_orbt_kline, as_of=FixedClock.at)
        self.assertEqual(len(orbt_tried), 2)
        self.assertEqual(b_meta['ticker'], 'usORBT.N')
        self.assertEqual(b_rows[-1]['date'], '2026-12-28')

        # Already-suffixed US code does not duplicate .OQ/.N.
        _, _, cands_oq = fms._kline_candidates('NVDA.OQ', 'USD')
        self.assertEqual(cands_oq, ['usNVDA.OQ'])
        _, _, cands_plain = fms._kline_candidates('VOO', 'USD')
        self.assertEqual(cands_plain, ['usVOO.OQ', 'usVOO.N', 'usVOO.AM', 'usVOO'])
        self.assertEqual(fms._kline_candidates('VOO.AM', 'USD')[2], ['usVOO.AM'])
        def am_history(url):
            if 'usVOO.AM' in url:
                return _kline_payload('usVOO.AM', [['2026-12-28', '10', '11', '12', '9']])
            return {'code': 0, 'data': {}}
        rows, meta = fms.fetch_tencent_kline('VOO', 'USD', fetcher=am_history)
        self.assertEqual((meta['ticker'], rows[-1]['close']), ('usVOO.AM', 11))

    # 5) SEC EDGAR US financials + Eastmoney HK/US F10 wired into stock_research_data.fetch_research.
    def test_stock_research_fallbacks_for_hk_f10_us_f10_sec_edgar_and_tencent_kline(self):
        # 5a) HK stock: Tencent kline + Eastmoney HK F10 company profile.
        hk_kline = lambda u: _kline_payload('hk09990', [['2026-12-28', '140', '142', '143', '139', '500']], key='day')
        hk_f10 = lambda u: {
            'success': True,
            'result': {'data': [{
                'SECUCODE': '09990.HK', 'ORG_NAME': '星环虚构公司集团控股有限公司',
                'BELONG_INDUSTRY': '互联网零售', 'ORG_PROFILE': '全球领先电商与云计算公司',
                'MAIN_BUSINESS': '电商与云计算', 'WEB_SITE': 'issuer.example.invalid',
            }]},
        }
        hk_res = stock_research_data.fetch_research(
            '9990.HK', 'HKD',
            kline_fetcher=hk_kline,
            profile_fetcher=hk_f10,
        )
        self.assertTrue(hk_res['coverage']['history'])
        self.assertTrue(hk_res['coverage']['company'])
        self.assertEqual(hk_res['company']['name'], '星环虚构公司集团控股有限公司')
        self.assertEqual(hk_res['company']['source'], fms.EASTMONEY_HK_F10_SOURCE)
        self.assertTrue(any(a['provider'] == fms.TENCENT_KLINE_SOURCE and a['status'] == 'available'
                            for a in hk_res['source_attempts']))

        # 5b) US stock: Tencent kline (.N fallback) + Eastmoney US F10 + SEC EDGAR 10-K/20-F XBRL.
        us_kline = lambda u: (
            _kline_payload('usORBT.N', [['2026-12-28', '83.0', '84.2', '85.0', '82.5', '900']], key='qfqday')
            if 'usORBT.N' in u else json.dumps({'code': 0, 'data': {}})
        )
        us_f10 = lambda u: (
            {
                'success': True,
                'result': {'data': [{
                    'SECUCODE': 'ORBT.N', 'SECURITY_CODE': 'ORBT', 'ORG_NAME': 'Orbit Group Holding Ltd',
                    'GICS_INDUSTRY': 'Broadline Retail', 'ORG_PROFILE': 'E-commerce and cloud leader',
                    'WEB_SITE': 'https://issuer.example.invalid',
                }]},
            } if 'ORBT.N' in u else {'success': False, 'result': None}
        )
        sec_tickers = {'0': {'cik_str': 1577552, 'ticker': 'ORBT', 'title': 'Orbit Group Holding Ltd'}}
        sec_facts = {
            'facts': {
                'us-gaap': {
                    'Revenues': {'units': {'CNY': [
                        {'start': '2024-04-01', 'end': '2025-03-31', 'val': 996000000000, 'form': '20-F', 'filed': '2025-06-26'},
                    ]}},
                    'NetIncomeLoss': {'units': {'CNY': [
                        {'start': '2024-04-01', 'end': '2025-03-31', 'val': 130000000000, 'form': '20-F', 'filed': '2025-06-26'},
                    ]}},
                    'NetCashProvidedByUsedInOperatingActivities': {'units': {'CNY': [
                        {'start': '2024-04-01', 'end': '2025-03-31', 'val': 163000000000, 'form': '20-F', 'filed': '2025-06-26'},
                    ]}},
                    'PaymentsToAcquirePropertyPlantAndEquipment': {'units': {'CNY': [
                        {'start': '2024-04-01', 'end': '2025-03-31', 'val': 86000000000, 'form': '20-F', 'filed': '2025-06-26'},
                    ]}},
                }
            }
        }
        sec_calls = {'n': 0}

        def sec_fetch(url):
            sec_calls['n'] += 1
            if 'company_tickers.json' in url:
                return sec_tickers
            if 'CIK0001577552.json' in url:
                return sec_facts
            raise AssertionError(url)

        us_res = stock_research_data.fetch_research(
            'ORBT', 'USD',
            kline_fetcher=us_kline,
            profile_fetcher=us_f10,
            sec_fetcher=sec_fetch,
        )
        self.assertTrue(us_res['coverage']['history'])
        self.assertTrue(us_res['coverage']['company'])
        self.assertTrue(us_res['coverage']['financials'])
        self.assertEqual(us_res['company']['name'], 'Orbit Group Holding Ltd')
        latest = us_res['financials']['latest']
        self.assertEqual(latest['period_end'], '2025-03-31')
        self.assertEqual(latest['currency'], 'CNY')
        self.assertEqual(latest['revenue'], 996000000000.0)
        self.assertEqual(latest['net_income'], 130000000000.0)
        self.assertEqual(latest['operating_cash_flow'], 163000000000.0)
        self.assertEqual(latest['capital_expenditure'], 86000000000.0)
        self.assertTrue(latest['complete'])
        self.assertEqual(latest['source'], fms.SEC_EDGAR_SOURCE)

    # 6) All external sources fail -> gracefully preserves prior cached valid data without overwriting with nulls!
    def test_all_external_sources_fail_preserves_prior_cached_dividends_and_valuations(self):
        with self.store.db() as db:
            aid = self.store.account(db, '合成A股', 'CNY')
            self.store.insert_position(db, dict(
                account_id=aid, name='合成电力', symbol='600900.SS', quote_symbol='600900.SS',
                currency='CNY', quantity=100, price=28.0, cost_basis=2500.0,
                asset_class='equity', strategy='direct', region='CN',
                provider='yahoo', quote_date='2026-12-28', quote_source='已存估值', sync_error='',
            ))
            db.execute(
                "INSERT OR REPLACE INTO market_profiles VALUES('yahoo','600900.SS','CNY',?,?,?)",
                (
                    json.dumps(dict(
                        price=28.0, quote_date='2026-12-28', currency='CNY',
                        pe_ttm=18.0, pb=3.1, ttm_dividend=1.0, ttm_as_of='2026-12-28',
                        history_complete=True,
                        dividends=[dict(ex_date='2026-07-10', amount_per_share=1.0, currency='CNY')],
                        fetched_at='2026-12-28T08:00:00+08:00',
                    ), ensure_ascii=False),
                    '2026-12-28T08:00:00+08:00',
                    '',
                ),
            )

        with patch('connectors.request_json', side_effect=connectors.ConnectorTransientError('all down')), \
                patch.object(fms, '_http_get', side_effect=OSError('all down')), \
                patch.object(tencent_market, 'fetch_quote', side_effect=OSError('tencent down')), \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7.0, 'HKD': 0.9}, '合成汇率')):
            app.sync_quotes(self.store, force_profiles=True, include_funds=False)

        with self.store.db() as db:
            prof = json.loads(db.execute("SELECT data FROM market_profiles WHERE symbol='600900.SS'").fetchone()[0])
        self.assertEqual(prof['price'], 28.0)
        self.assertEqual(prof['pe_ttm'], 18.0)
        self.assertEqual(prof['pb'], 3.1)
        self.assertEqual(prof['ttm_dividend'], 1.0)
        self.assertTrue(prof['history_complete'])
        self.assertEqual(len(prof['dividends']), 1)

    # 7) Health probe script check_free_sources.run_checks (pass + failure exit codes, read-only DB check).
    def test_check_free_sources_run_checks_pass_fail_and_readonly_db(self):
        import check_free_sources
        from types import SimpleNamespace

        class FakeSources:
            def __init__(self, fail_sec=False):
                self.fail_sec = fail_sec

            def fetch_tencent_quote(self, sym, curr):
                if curr == 'CNY':
                    return dict(price=29.5, pe_ttm=18.2, pb=3.1, date='2026-12-29')
                return dict(price=142.0 if curr == 'HKD' else 548.0, pe_ttm=20.0, pb=None, date='2026-12-29')

            def fetch_tencent_kline(self, sym, curr, count=30):
                rows = [
                    dict(date='2026-12-24', close=100.0),
                    dict(date='2026-12-28', close=101.0),
                    dict(date='2026-12-29', close=102.0),
                ]
                return rows, dict(ticker=f'mock:{sym}', as_of='2026-12-29')

            def fetch_eastmoney_a_share_dividends(self, sym):
                return dict(dividends=[dict(ex_date='2026-07-10', amount_per_share=1.0)], ttm_dividend=1.0)

            def fetch_eastmoney_hk_profile(self, sym):
                return dict(company=dict(name='合成港股公司'))

            def fetch_eastmoney_us_profile(self, sym):
                return dict(company=dict(name='Synthetic US Corp'))

            def fetch_sec_edgar_financials(self, sym):
                if self.fail_sec:
                    raise OSError('SEC timeout')
                return dict(financials=dict(reports=[dict(period_end='2025-01-26', currency='USD')]))

        # Seed healthy DB status (hithink error='', daily_update_status profile_error=False).
        with self.store.db() as db:
            db.execute("UPDATE connections SET last_sync='2026-12-29T18:00:00+08:00', error='' WHERE provider='hithink'")
            self.store.put_setting(db, 'daily_update_status', dict(outcome='success', profile_error=False, errors=[]))

        report_ok = check_free_sources.run_checks(
            db_path=self.store.path, sources=FakeSources(fail_sec=False), today_date=date(2026, 12, 29),
        )
        self.assertTrue(report_ok['ok'])
        self.assertEqual(report_ok['passed'], 8)
        self.assertEqual(report_ok['total'], 8)
        self.assertTrue(all(isinstance(c['latency_ms'], int) and c['ok'] for c in report_ok['checks']))

        # Failure in SEC EDGAR or DB profile_error returns ok=False and exit code 1.
        with self.store.db() as db:
            self.store.put_setting(db, 'daily_update_status', dict(outcome='partial', profile_error=True, errors=['err']))
        report_fail = check_free_sources.run_checks(
            db_path=self.store.path, sources=FakeSources(fail_sec=True), today_date=date(2026, 12, 29),
        )
        self.assertFalse(report_fail['ok'])
        by_name = {c['name']: c for c in report_fail['checks']}
        self.assertFalse(by_name['sec_edgar_financials']['ok'])
        self.assertFalse(by_name['prod_db_status']['ok'])

        with patch.object(check_free_sources, 'run_checks', return_value=report_ok), \
                patch('builtins.print'):
            self.assertEqual(check_free_sources.main(['--json']), 0)
        with patch.object(check_free_sources, 'run_checks', return_value=report_fail), \
                patch('builtins.print'):
            self.assertEqual(check_free_sources.main(['--json']), 1)


if __name__ == '__main__':
    unittest.main()
