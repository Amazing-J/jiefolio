import secrets
SYNTHETIC_VALUE_1=secrets.token_urlsafe(24)
from tests import support
"""Synthetic regression tests for disabling cloud Yahoo direct, HiThink optimizations,
A-share dividend preservation, and stock research stale-error cleanup."""
from contextlib import ExitStack
from datetime import date, datetime, time, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import app
import connectors
import dividend_public_cache as public
import portfolio_tools
import stock_analysis
import stock_research_data
import tencent_market


class FixedClock(datetime):
    at = datetime(2026, 12, 29, 18, 0, tzinfo=app.TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz)


def chart_with_dividends(symbol='600519.SS', currency='CNY', price=1520.0, div_amount=25.5):
    tz_name = 'Asia/Shanghai' if currency == 'CNY' else 'Asia/Hong_Kong' if currency == 'HKD' else 'America/New_York'
    zone = ZoneInfo(tz_name)
    end_day = FixedClock.at.date() - timedelta(days=1 if currency == 'USD' else 0)
    start_day = end_day - timedelta(days=420)
    stamps = []
    closes = []
    adj = []
    cur = start_day
    while cur <= end_day:
        if cur.weekday() < 5:
            dt = datetime.combine(cur, time(15, 0), zone)
            stamps.append(int(dt.timestamp()))
            closes.append(price)
            adj.append(price * 0.95)
        cur += timedelta(days=1)
    div_day = end_day - timedelta(days=90)
    div_ts = int(datetime.combine(div_day, time(15, 0), zone).timestamp())
    meta = dict(
        symbol=symbol,
        currency=currency,
        instrumentType='EQUITY',
        exchangeTimezoneName=tz_name,
        regularMarketTime=stamps[-1],
        regularMarketPrice=price,
        gmtoffset=int(datetime.combine(end_day, time(15, 0), zone).utcoffset().total_seconds()),
    )
    return dict(
        chart=dict(
            result=[dict(
                meta=meta,
                timestamp=stamps,
                events=dict(dividends={str(div_ts): dict(date=div_ts, amount=div_amount)}),
                indicators=dict(adjclose=[dict(adjclose=adj)], quote=[dict(close=closes)]),
            )],
            error=None,
        )
    )


class HithinkAndYahooDisableTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        FixedClock.at = datetime(2026, 12, 29, 18, 0, tzinfo=app.TZ)
        for mod in (app, connectors, public, portfolio_tools, stock_research_data, stock_analysis, tencent_market):
            self.stack.enter_context(patch.object(mod, 'datetime', FixedClock))
        self.stack.enter_context(patch.object(public, 'DEFAULT_ROOT', self.root / 'public'))
        self.stack.enter_context(patch.object(app, 'YAHOO_DIRECT_ENABLED', False))
        self.stack.enter_context(patch.object(stock_research_data, 'YAHOO_DIRECT_ENABLED', False))
        # Keep unit tests strictly offline and deterministic (no live network calls).
        import free_market_sources
        self.stack.enter_context(patch.object(free_market_sources, '_http_get', side_effect=OSError('offline in unit test')))
        self.stack.enter_context(patch.object(free_market_sources.time, 'sleep'))
        self.store = support.ScheduledStore(self.root / 'synthetic.db', seed=False)
        with self.store.db() as db:
            db.executemany(
                "INSERT INTO fx VALUES(?,?,?,'合成汇率','')",
                [(c, r, '2026-12-29') for c, r in [('CNY', 1.0), ('USD', 7.0), ('HKD', 0.9)]],
            )
        self.manager = self.store.integrations
        self.manager.save('hithink', {'api_key': SYNTHETIC_VALUE_1})
        self.manager.sources({'stock_source': 'hithink', 'fund_source': 'hithink'})

    def _apply_futu_hk(self, symbol='0700.HK', price=420.0):
        self.manager.save('futu', {})
        with self.store.db() as db:
            aid = self.store.account(db, '合成富途', 'HKD')
        day_str = FixedClock.at.date().isoformat()
        rows = [
            connectors.position(symbol, 100, price, 'HKD', day_str, '合成腾讯', cls='equity', cost=35000.0),
            connectors.cash_position(1000.0, 'HKD', day_str),
        ]
        payload = dict(
            external_id='F_SYN',
            label='富途 · F_SYN',
            as_of=FixedClock.at.isoformat(timespec='seconds'),
            positions=rows,
            complete=True,
            warnings=[],
            reported_total=100 * price + 1000.0,
            report_currency='HKD',
            activity=[],
        )
        ident = self.manager.stage('futu', payload)
        self.manager.apply(ident, aid, confirmed=True, auto_apply=True)
        return aid

    def _add_a_share(self, symbol='600519.SS', name='合成白酒', price=1500.0):
        with self.store.db() as db:
            aid = self.store.account(db, '合成A股账户', 'CNY')
            pid = self.store.insert_position(db, dict(
                account_id=aid, name=name, symbol=symbol, quote_symbol=symbol,
                currency='CNY', quantity=10, price=price, cost_basis=14000.0,
                asset_class='equity', strategy='direct', region='CN',
                provider='yahoo', quote_date='2026-12-28', quote_source='已存估值', sync_error='',
            ))
        return aid, pid

    def test_premarket_snapshot_day_is_not_a_new_trading_day(self):
        FixedClock.at = datetime(2026, 12, 30, 9, 5, tzinfo=app.TZ)
        _, pid = self._add_a_share('600900.SS', '合成电力', 20)
        self.store.tools.save_watch(dict(name='合成自选', symbol='000001.SZ', currency='CNY',
                                         provider='yahoo', asset_class='equity', strategy='direct'))

        def snapshot(path, params):
            return dict(timestamp=int(FixedClock.at.timestamp() * 1000),
                        item=[dict(thscode=code, last_price=23, pe_ttm=8, pb_mrq=1)
                              for code in params['thscodes'].split(',')])

        with patch.object(self.manager, 'hithink_request', side_effect=snapshot), \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7, 'HKD': .9}, '合成')), \
                patch.object(app.market_radar, 'refresh', return_value=[]):
            self.assertTrue(app.daily_update(self.store, FixedClock.at))
            with self.store.db() as db:
                batch = self.store.get_settings(db)['daily_update_status']
                marks = [json.loads(r[0]) for r in db.execute('SELECT data FROM market_profiles')]
                price = db.execute('SELECT price, quote_date FROM positions WHERE id=?', (pid,)).fetchone()
            self.assertEqual(batch['outcome'], 'success')
            self.assertEqual(batch['market_checks'][0]['refreshed'], 2)
            self.assertEqual(tuple(price), (23, '2026-12-29'))
            self.assertEqual([(r['price'], r['quote_date']) for r in marks], [tuple(price)] * 2)
            for at, expected in [('2026-12-30T16:30', '2026-12-30'), ('2026-12-27T09:05', '2026-12-25'),
                                 ('2026-12-28T09:05', '2026-12-25')]:
                FixedClock.at = datetime.fromisoformat(at).replace(tzinfo=app.TZ)
                self.assertEqual(self.manager._hithink_stock_quote('600900.SS')[1], expected)

    def test_snapshot_time_determines_the_same_session_for_holding_and_product(self):
        _, pid = self._add_a_share('600900.SS', '合成电力', 20)
        with self.store.db() as db:
            db.execute("UPDATE positions SET quote_date='2026-02-12'")
            db.execute("UPDATE fx SET as_of='2026-02-12'")
        for now, observed, expected in (
                ('2026-02-24T08:00', '2026-02-24T08:00', '2026-02-13'),
                ('2026-10-08T08:00', '2026-10-08T08:00', '2026-09-30'),
                ('2026-10-08T10:00', '2026-10-08T08:00', '2026-09-30'),
                ('2026-10-12T10:00', '2026-10-11T15:00', '2026-10-09'),
                ('2027-01-04T08:00', '2027-01-04T08:00', '2026-12-31')):
            with self.subTest(now=now):
                self.manager.cache.clear()
                FixedClock.at = datetime.fromisoformat(now).replace(tzinfo=app.TZ)
                stamp = datetime.fromisoformat(observed).replace(tzinfo=app.TZ)
                data = dict(timestamp=int(stamp.timestamp()*1000),
                            item=[dict(thscode='600900.SH', last_price=23, pe_ttm=8, pb_mrq=1)])
                with patch.object(self.manager, 'hithink_request', return_value=data), \
                        patch.object(app, 'fetch_fx_rates', return_value=(expected, {'USD': 7, 'HKD': .9}, '合成')):
                    self.assertEqual(self.manager._hithink_stock_quote('600900.SS')[1], expected)
                    app.sync_quotes(self.store, True, True)
                with self.store.db() as db:
                    price = db.execute('SELECT price, quote_date FROM positions WHERE id=?', (pid,)).fetchone()
                    mark, error = db.execute('SELECT data, error FROM market_profiles').fetchone()
                self.assertEqual(tuple(price), (23, expected))
                self.assertEqual((json.loads(mark)['quote_date'], error), (expected, ''))

    def test_single_and_batch_reject_wrong_listing_and_boolean_prices(self):
        for code, price in [('600519.SH', 123), ('600900.SH', True), ('600900.SH', False)]:
            data = dict(timestamp=int(FixedClock.at.timestamp()*1000), item=[dict(thscode=code, last_price=price)])
            with self.subTest(code=code, price=price), patch.object(self.manager, 'hithink_request', return_value=data):
                with self.assertRaises(connectors.ConnectorError):
                    self.manager._hithink_stock_quote('600900.SS')
                self.assertEqual(self.manager.prime_stock_quotes(['600900.SS'])['cached'], 0)
                self.assertNotIn(('hithink', 'stock', '600900.SS'), self.manager.cache)

    def test_batch_rejects_conflicts_without_discarding_a_valid_sibling(self):
        data = dict(timestamp=int(FixedClock.at.timestamp()*1000), item=[
            dict(thscode='600900.SH', last_price=23), dict(thscode='600900.SH', last_price=24),
            dict(thscode='600519.SH', last_price=True), dict(thscode='000001.SZ', last_price=17)])
        with patch.object(self.manager, 'hithink_request', return_value=data):
            self.assertEqual(self.manager.prime_stock_quotes(['600900.SS','600519.SS','000001.SZ'])['cached'], 1)
            self.assertEqual(self.manager.cache[('hithink', 'stock', '000001.SZ')][1][0], 17)
            with self.assertRaises(connectors.ConnectorError):
                self.manager._hithink_stock_quote('600900.SS')

    def test_cannot_infer_a_session_from_a_future_or_stale_stamp(self):
        for now, observed in [('2026-10-08T08:00', '2026-10-08T09:30'),
                              ('2026-10-08T08:00', '2026-09-24T15:00')]:
            FixedClock.at = datetime.fromisoformat(now).replace(tzinfo=app.TZ)
            stamp = datetime.fromisoformat(observed).replace(tzinfo=app.TZ)
            data = dict(timestamp=int(stamp.timestamp()*1000), item=[dict(thscode='600900.SH', last_price=23)])
            with self.subTest(now=now, observed=observed), patch.object(self.manager, 'hithink_request', return_value=data):
                with self.assertRaises(connectors.ConnectorError):
                    self.manager._hithink_stock_quote('600900.SS')
                self.assertEqual(self.manager.prime_stock_quotes(['600900.SS'])['cached'], 0)

    def test_spring_festival_session_does_not_exempt_an_old_snapshot(self):
        FixedClock.at = datetime(2026, 2, 24, 8, tzinfo=app.TZ)
        stale = datetime(2026, 2, 13, 9, 35, tzinfo=app.TZ)
        with self.assertRaisesRegex(connectors.ConnectorError, '超过10日'):
            connectors._mainland_snapshot_day(stale)
        for observed in (FixedClock.at - timedelta(days=10), FixedClock.at):
            self.assertEqual(connectors._mainland_snapshot_day(observed), '2026-02-13')

    def test_tencent_fallback_uses_its_own_snapshot_time(self):
        FixedClock.at = datetime(2026, 10, 8, 10, tzinfo=app.TZ)
        row = dict(price=23, currency='CNY', date='2026-10-08', source=tencent_market.SOURCE,
                   timestamp='2026-10-08T08:00:00+08:00')
        with patch.object(self.manager, 'hithink_request', side_effect=connectors.ConnectorError('合成失败')), \
                patch.object(tencent_market, 'fetch_quote', return_value=row):
            self.assertEqual(self.manager.quote('stock', '600900.SS', None)[1], '2026-09-30')
        with patch('free_market_sources.fetch_tencent_quote', return_value=row):
            self.assertEqual(app.yahoo_quote('600900.SS')[1], '2026-09-30')
            row['timestamp'] = '2026-10-08T11:00:00+08:00'
            with self.assertRaises(app.YahooUnavailable):
                app.yahoo_quote('600900.SS')

    def test_manual_broker_reuse_does_not_hide_failed_product_refresh(self):
        self._add_a_share('600900.SS', '合成电力', 20)
        slot = app.today() + '/morning'
        failed = dict(slot=slot, outcome='partial', profile_error=True, errors=['产品行情不可用'])
        old = dict(price=21, quote_date='2026-12-28', currency='CNY', quote_source='独立行情')
        with self.store.db() as db:
            self.store.put_setting(db, 'daily_update_attempt', slot)
            self.store.put_setting(db, 'daily_update_status', failed)
            db.execute("INSERT INTO market_profiles VALUES('yahoo','600900.SS','CNY',?,?,?)",
                       (json.dumps(old), '2026-12-28T18:00:00+08:00', '行情不可用'))
        reuse = (22, '2026-12-29', 'CNY', connectors.BROKER_REUSE_PREFIX + '合成')
        with patch.object(self.manager, 'hithink_request', side_effect=connectors.ConnectorError('行情不可用')), \
                patch.object(tencent_market, 'fetch_quote', side_effect=OSError('腾讯不可用')), \
                patch.object(self.manager, 'broker_stock_quote', return_value=reuse), \
                patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD': 7, 'HKD': .9}, '合成')):
            results = app.sync_quotes(self.store, True, True)
        profile, = [r for r in results if r.get('scope') == 'profile']
        self.assertFalse(profile['quote_updated'])
        with self.store.db() as db:
            self.assertEqual(self.store.get_settings(db)['daily_update_status'], failed)
            self.assertEqual(db.execute('SELECT error FROM market_profiles').fetchone()[0], '行情不可用')
        self.assertEqual(profile['error'], '行情不可用')

    def test_invalid_stock_marks_do_not_replace_a_valid_previous_close(self):
        FixedClock.at = datetime(2026, 12, 30, 9, 5, tzinfo=app.TZ)
        def refresh(price, day):
            return self.store.tools.refresh_marks({('yahoo', '600900.SS', 'CNY'): dict(name='合成')},
                lambda symbol: (price, day, 'CNY', '合成'))[0]
        self.assertTrue(refresh(23, '2026-12-29')['ok'])
        for price in (0, -1, float('nan'), float('inf')):
            self.assertFalse(refresh(price, '2026-12-29')['ok'])
        with self.store.db() as db:
            mark = json.loads(db.execute('SELECT data FROM market_profiles').fetchone()[0])
            self.assertEqual((mark['price'], mark['quote_date']), (23, '2026-12-29'))
        for day in ('2026-12-31', '2026-12-30', '2026-12-27', '2026-11-30'):
            with self.store.db() as db:
                db.execute('DELETE FROM market_profiles')
            self.assertFalse(refresh(24, day)['ok'])

    def test_current_schwab_retries_stale_errors_and_forced_refresh_only(self):
        FixedClock.at = datetime(2026, 12, 30, 12, tzinfo=app.TZ)
        slot = app.today() + '/morning'
        brokers = {}
        for symbol, provider in [('SYNX', 'tos'), ('SYNY', 'schwab'), ('SYNZ', 'tos')]:
            self.store.tools.save_watch(dict(name=symbol, symbol=symbol, currency='USD', provider='yahoo',
                                             asset_class='equity', strategy='direct'))
            brokers[connectors.stock_symbol_key(symbol, 'USD')] = dict(
                provider=provider, is_current=True, age_days=1, tier=40,
                quote_date='2026-12-29', currency='USD', price=23)
            old = dict(price=20, quote_date='2026-12-28', currency='USD', fetched_at=FixedClock.at.isoformat(),
                       history_error='Yahoo 403' if symbol == 'SYNY' else '')
            with self.store.db() as db:
                db.execute("INSERT INTO market_profiles VALUES('yahoo',?,'USD',?,?,?)",
                           (symbol, json.dumps(old), old['fetched_at'], 'Yahoo暂不可用：已熔断' if symbol == 'SYNX' else ''))
        fresh = dict(price=24, currency='USD', date='2026-12-29', source='腾讯合成', timestamp='2026-12-29T16:00:00-05:00')
        with patch.object(self.manager, 'verified_broker_stock_quotes', return_value=(brokers, {})), \
                patch('free_market_sources.fetch_tencent_quote', return_value=fresh) as quote, \
                patch.object(app, 'fetch_fx_rates', return_value=(app.today(), {'USD': 7, 'HKD': .9}, '合成')):
            quote.side_effect = OSError('合成行情不可用')
            failed = [r for r in app.sync_quotes(self.store) if r.get('scope') == 'profile' and not r['ok']]
            self.assertEqual(len(failed), 2)
            with self.store.db() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM market_profiles WHERE error!=''").fetchone()[0], 2)
            quote.side_effect = None
            quote.reset_mock()
            app.sync_quotes(self.store)
            self.assertCountEqual([call.args[0] for call in quote.call_args_list], ['SYNX', 'SYNY'])
            with self.store.db() as db:
                self.store.put_setting(db, 'daily_update_attempt', slot)
                self.store.put_setting(db, 'daily_update_status', dict(slot=slot, outcome='partial',
                                       profile_error=True, errors=['产品资料失败']))
                for row in db.execute("SELECT data,error FROM market_profiles WHERE symbol!='SYNZ'"):
                    self.assertFalse(row['error'] or json.loads(row['data']).get('history_error'))
                    self.assertEqual(json.loads(row['data'])['price'], 24)
            quote.reset_mock()
            profiles = [r for r in app.sync_quotes(self.store, True, True) if r.get('scope') == 'profile']
            self.assertEqual(quote.call_count, 3)
            self.assertTrue(all(r['quote_updated'] and r['ok'] for r in profiles))
            self.assertEqual(self.store.overview()['settings']['daily_update_status']['outcome'], 'success')

    def _assert_schwab_quote_failure(self, provider, *, force=False, error='', history_error=''):
        key = ('yahoo', 'SYNX', 'USD')
        old = dict(price=20, quote_date='2026-12-28', currency='USD', history_error=history_error)
        with self.store.db() as db:
            db.execute("INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)",
                       (*key, json.dumps(old), FixedClock.at.isoformat(), error))
        broker = dict(provider=provider, is_current=True, age_days=1)
        with patch('free_market_sources.fetch_tencent_quote', side_effect=OSError('合成行情中断')) as quote:
            result, = self.store.tools.refresh_marks(
                {key: dict(name='合成')}, app.yahoo_quote, force=force, include_profiles=True,
                broker_quotes={connectors.stock_symbol_key('SYNX', 'USD'): broker}, selected='hithink')
        quote.assert_called_once_with('SYNX', 'USD')
        self.assertIs(result['ok'], False)
        self.assertFalse(result['quote_updated'])
        self.assertIn('合成行情中断', result['error'])
        with self.store.db() as db:
            row = db.execute("SELECT data,error FROM market_profiles WHERE symbol='SYNX'").fetchone()
            self.assertEqual(row['error'], result['error'])
            self.assertEqual(json.loads(row['data'])['price'], 20)

    def test_snaptrade_retry_keeps_tencent_failure_visible_for_either_prior_error(self):
        for previous in (dict(error='Yahoo暂不可用：已熔断'), dict(history_error='Yahoo 403')):
            with self.subTest(previous=previous):
                self._assert_schwab_quote_failure('snaptrade', **previous)

    def test_forced_schwab_refresh_cannot_hide_tencent_failure_behind_current_broker(self):
        for provider in ('snaptrade', 'schwab', 'tos'):
            with self.subTest(provider=provider):
                self._assert_schwab_quote_failure(provider, force=True)

    def test_disabled_yahoo_does_not_trip_on_broker_covered_tencent_misses(self):
        FixedClock.at = datetime(2026, 12, 30, 9, 5, tzinfo=app.TZ)
        covered = ['SYN' + str(i) for i in range(app.YAHOO_MAX_CONSECUTIVE_OUTAGES)]
        symbols = covered + ['1024.HK', 'SYNZ']
        brokers = {}
        for symbol in symbols:
            curr = connectors.market_currency(symbol)
            self.store.tools.save_watch(dict(name=symbol, symbol=symbol, currency=curr, provider='yahoo',
                                             asset_class='equity', strategy='direct'))
            if symbol in covered:
                brokers[connectors.stock_symbol_key(symbol, curr)] = dict(
                    provider='snaptrade', is_current=True, age_days=1, tier=40,
                    quote_date='2026-12-29', currency=curr, price=23)

        def tencent(symbol, currency):
            if symbol in covered:
                raise OSError('synthetic outage')
            return dict(price=23, currency=currency, date='2026-12-29', source='腾讯合成',
                        timestamp='2026-12-29T16:00:00' + ('-05:00' if currency == 'USD' else '+08:00'))

        with patch.object(self.manager, 'verified_broker_stock_quotes', return_value=(brokers, {})), \
                patch('free_market_sources.fetch_tencent_quote', side_effect=tencent) as quote, \
                patch.object(app, 'fetch_json') as yahoo, patch.object(app.market_radar, 'refresh', return_value=[]), \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7, 'HKD': .9}, '合成')):
            self.assertTrue(app.daily_update(self.store, FixedClock.at))
        yahoo.assert_not_called()
        self.assertEqual(quote.call_count, len(symbols))
        with self.store.db() as db:
            batch = self.store.get_settings(db)['daily_update_status']
            self.assertFalse(db.execute("SELECT 1 FROM market_profiles WHERE error!=''").fetchone())
        self.assertFalse(batch.get('profile_error'))
        self.assertEqual(batch['outcome'], 'success')
        self.assertEqual(batch['market_checks'][0]['failed'], 0)
        self.assertEqual(batch['market_checks'][0]['refreshed'], 2)

    def test_daily_update_with_hithink_and_futu_skips_yahoo_and_clears_stale_403_without_profile_error(self):
        self._apply_futu_hk('0700.HK', 420.0)
        self._add_a_share('600519.SS', '合成白酒', 1500.0)
        # Seed a stale Yahoo 403 history_error on 0700.HK and valid prior dividends on 600519.SS.
        with self.store.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO market_profiles VALUES('yahoo','0700.HK','HKD',?,?,?)",
                (
                    json.dumps(dict(
                        price=410.0, quote_date='2026-12-28', currency='HKD',
                        history_error='分红历史暂不可用：HTTP Error 403: Forbidden',
                        fetched_at='2026-12-28T08:00:00+08:00',
                    ), ensure_ascii=False),
                    '2026-12-28T08:00:00+08:00',
                    '',
                ),
            )
            db.execute(
                "INSERT OR REPLACE INTO market_profiles VALUES('yahoo','600519.SS','CNY',?,?,?)",
                (
                    json.dumps(dict(
                        price=1500.0, quote_date='2026-12-28', currency='CNY',
                        ttm_dividend=51.0, ttm_as_of='2026-12-28', history_complete=True,
                        dividends=[dict(ex_date='2026-06-20', amount_per_share=51.0, currency='CNY')],
                        fetched_at='2026-12-28T08:00:00+08:00',
                    ), ensure_ascii=False),
                    '2026-12-28T08:00:00+08:00',
                    '',
                ),
            )

        ts_ms = int(FixedClock.at.timestamp() * 1000)

        def fake_hithink(url, body=None, headers=None, form=False, method=None):
            if '/api/a-share/prices/snapshot' in url:
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600519.SH', 'last_price': 1525.0}]}}
            if '/api/a-share/valuations/snapshot' in url:
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600519.SH', 'pe_ttm': 22.1, 'pb_mrq': 7.5}]}}
            raise AssertionError(url)

        with patch('connectors.request_json', side_effect=fake_hithink), \
                patch.object(app, 'fetch_json', side_effect=AssertionError('Yahoo direct must not be called')) as yahoo_http, \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7.0, 'HKD': 0.9}, '合成汇率')), \
                patch.object(app.market_radar, 'refresh', return_value=[]), \
                patch.object(self.manager, 'automatic', return_value={'status': 'success', 'results': []}):
            self.assertTrue(app.daily_update(self.store, FixedClock.at))

        yahoo_http.assert_not_called()
        with self.store.db() as db:
            status = self.store.get_settings(db)['daily_update_status']
            hk_prof = json.loads(db.execute("SELECT data FROM market_profiles WHERE symbol='0700.HK'").fetchone()[0])
            cn_prof = json.loads(db.execute("SELECT data FROM market_profiles WHERE symbol='600519.SS'").fetchone()[0])
            ht_conn = dict(db.execute("SELECT last_sync, error FROM connections WHERE provider='hithink'").fetchone())

        self.assertEqual(status['outcome'], 'success')
        self.assertFalse(status.get('profile_error', False))
        self.assertEqual(status['errors'], [])
        # Stale Yahoo 403 error on HK stock cleared.
        self.assertEqual(hk_prof.get('history_error'), '')
        # A-share updated price + PE/PB while PRESERVING prior valid dividend history!
        self.assertEqual(cn_prof['price'], 1525.0)
        self.assertEqual(cn_prof['pe_ttm'], 22.1)
        self.assertEqual(cn_prof['pb'], 7.5)
        self.assertEqual(cn_prof['ttm_dividend'], 51.0)
        self.assertTrue(cn_prof['history_complete'])
        self.assertEqual(len(cn_prof['dividends']), 1)
        self.assertEqual(cn_prof['history_error'], '')
        # hithink connections.last_sync updated during real sync!
        self.assertEqual(ht_conn['last_sync'], FixedClock.at.isoformat(timespec='seconds'))
        self.assertEqual(ht_conn['error'], '')

    def test_offline_public_cache_supplies_dividends_without_yahoo_direct_calls(self):
        self._add_a_share('600519.SS', '合成白酒', 1500.0)
        chart_url = (
            'https://query1.finance.yahoo.com/v8/finance/chart/600519.SS'
            '?interval=1d&events=div,splits&period1=1600000000&period2=1800000000'
        )
        public.write_payload(
            chart_url,
            chart_with_dividends('600519.SS', 'CNY', price=1520.0, div_amount=25.5),
            fetched_at=FixedClock.at - timedelta(hours=2),
        )
        ts_ms = int(FixedClock.at.timestamp() * 1000)

        def fake_hithink(url, body=None, headers=None, form=False, method=None):
            if '/api/a-share/prices/snapshot' in url:
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600519.SH', 'last_price': 1530.0}]}}
            if '/api/a-share/valuations/snapshot' in url:
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600519.SH', 'pe_ttm': 21.8, 'pb_mrq': 7.4}]}}
            raise AssertionError(url)

        with patch('connectors.request_json', side_effect=fake_hithink), \
                patch.object(app, 'fetch_json', side_effect=AssertionError('no direct Yahoo')), \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7.0, 'HKD': 0.9}, '合成汇率')):
            app.sync_quotes(self.store, force_profiles=True, include_funds=False)

        with self.store.db() as db:
            prof = json.loads(db.execute("SELECT data FROM market_profiles WHERE symbol='600519.SS'").fetchone()[0])
        self.assertEqual(prof['price'], 1530.0)
        self.assertEqual(prof['pe_ttm'], 21.8)
        self.assertEqual(prof['pb'], 7.4)
        self.assertTrue(prof['history_complete'])
        self.assertAlmostEqual(prof['ttm_dividend'], 25.5)
        self.assertEqual(prof['history_error'], '')

    def test_refresh_marks_preserves_real_profile_history_error_instead_of_wiping(self):
        self._add_a_share('600519.SS', '合成白酒', 1500.0)
        fake_profile = dict(
            price=1510.0, quote_date='2026-12-29', currency='CNY',
            ttm_dividend=None, ttm_as_of='2026-12-29', history_complete=False,
            split_warning=False, dividends=[], dividend_calendar=[],
            history_error='富途派息日程未取得，可能需升级OpenD或开通权限',
            calendar_error='', source='富途 OpenAPI', fetched_at=FixedClock.at.isoformat(timespec='seconds'),
        )
        with patch.object(self.manager, 'profile', return_value=fake_profile):
            results = self.store.tools.refresh_market(
                None, lambda s: (1510.0, '2026-12-29', 'CNY', '富途 OpenAPI'), None, force=True, include_funds=False,
            )
        self.assertEqual(len(results), 1)
        self.assertIn('富途派息日程未取得', results[0]['error'])
        with self.store.db() as db:
            prof = json.loads(db.execute("SELECT data FROM market_profiles WHERE symbol='600519.SS'").fetchone()[0])
        self.assertEqual(prof['history_error'], '富途派息日程未取得，可能需升级OpenD或开通权限')

    def test_hithink_batch_valuations_reduce_25_stocks_to_2_calls(self):
        symbols = [f'600{i:03d}.SS' for i in range(1, 26)]
        ts_ms = int(FixedClock.at.timestamp() * 1000)
        val_calls = []

        def fake_hithink(url, body=None, headers=None, form=False, method=None):
            if '/api/a-share/prices/snapshot' in url:
                codes = url.split('thscodes=')[1].replace('%2C', ',').split(',')
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': c, 'last_price': 10.0} for c in codes]}}
            if '/api/a-share/valuations/snapshot' in url:
                val_calls.append(url)
                codes = url.split('thscodes=')[1].replace('%2C', ',').split(',')
                return {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': c, 'pe_ttm': 12.5, 'pb_mrq': 1.4} for c in codes]}}
            raise AssertionError(url)

        with patch('connectors.request_json', side_effect=fake_hithink):
            primed = self.manager.prime_stock_quotes(symbols)
            self.assertEqual(primed['cached'], 25)
            self.assertEqual(len(val_calls), 2)
            # Subsequent profile() calls hit the 60s valuation cache with 0 extra HTTP requests.
            for sym in symbols:
                prof = self.manager.profile(sym, lambda _: None)
                self.assertEqual((prof['pe_ttm'], prof['pb']), (12.5, 1.4))
            self.assertEqual(len(val_calls), 2)

    def test_hithink_retry_backoff_auth_error_status_and_tencent_fallback(self):
        ts_ms = int(FixedClock.at.timestamp() * 1000)
        # 1) Retry on 429 rate-limit + transient transport error, then succeed.
        seq = [
            connectors.ConnectorHTTPError('HTTP 429', 429, {'code': 4001, 'message': 'rate_limited'}),
            connectors.ConnectorTransientError('timeout'),
            {'code': 0, 'data': {'timestamp': ts_ms, 'item': [{'thscode': '600519.SH', 'last_price': 1540.0}]}},
        ]
        with patch('connectors.request_json', side_effect=seq) as req, patch('connectors.time.sleep') as sleep:
            data = self.manager.hithink_request('/api/a-share/prices/snapshot', {'thscodes': '600519.SH'})
        self.assertEqual(req.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(data['item'][0]['last_price'], 1540.0)

        # 2) Auth error is NOT retried and writes connections.error.
        with patch('connectors.request_json', side_effect=connectors.ConnectorHTTPError('HTTP 401', 401, {'code': 2001})) as req, \
                patch('connectors.time.sleep') as sleep:
            with self.assertRaisesRegex(connectors.ConnectorError, 'API Key'):
                self.manager.hithink_request('/api/a-share/prices/snapshot', {'thscodes': '600519.SH'})
        self.assertEqual(req.call_count, 1)
        sleep.assert_not_called()
        with self.store.db() as db:
            err = db.execute("SELECT error FROM connections WHERE provider='hithink'").fetchone()[0]
        self.assertIn('API Key', err)

        # 3) Complete HiThink outage falls back safely to tencent_market for A-share equity.
        self.manager.cache.clear()
        tencent_row = dict(price=1538.0, date='2026-12-29', timestamp='2026-12-29T15:00:00+08:00', source=tencent_market.SOURCE)
        with patch('connectors.request_json', side_effect=connectors.ConnectorTransientError('down')), \
                patch('connectors.time.sleep'), \
                patch.object(tencent_market, 'fetch_quote', return_value=tencent_row) as tq:
            q = self.manager.quote('stock', '600519.SS', lambda _: (_ for _ in ()).throw(AssertionError('no yahoo')))
        tq.assert_called_once_with('600519.SS', 'CNY')
        self.assertEqual(q[:3], (1538.0, '2026-12-29', 'CNY'))

    def test_stock_research_skips_yahoo_direct_and_clears_stale_futu_and_403_errors(self):
        self._add_a_share('600519.SS', '合成白酒', 1500.0)
        # Seed stock_research_cache with stale Futu rate-limit + Yahoo 403 errors from an earlier run.
        old_stamp = (FixedClock.at - timedelta(hours=2)).isoformat(timespec='seconds')
        stale_cache = dict(
            symbol='600519.SS', currency='CNY', security_type='EQUITY',
            source_schema_version=stock_research_data.SOURCE_SCHEMA_VERSION,
            company=dict(name='合成白酒', description='主营白酒', source='东方财富F10'),
            financials=dict(currency='CNY', reports=[dict(
                period_end='2025-12-31', period_type='annual', currency='CNY', unit='currency_units',
                revenue=1000, net_income=500, operating_cash_flow=600, capital_expenditure=50,
            )]),
            events=[dict(id='ann-1', symbol='600519.SS', kind='announcement', date='2026-12-20',
                         title='合成公告', url='https://www.cninfo.com.cn/new/disclosure/detail?stockCode=600519',
                         original_verified=False)],
            history=[],
            coverage=dict(history=False, company=True, financials=True, events=True),
            module_checks=dict(company=old_stamp, financials=old_stamp, events=old_stamp),
            module_check_status=dict(company='available', financials='available', events='available'),
            source_attempts=[dict(module='company', status='available', provider='东方财富F10')],
            data_provenance=[],
            errors=[
                '公开新闻未取得：HTTP Error 403: Forbidden',
                '资讯与事件补充失败：搜索资讯频率太高，请求失败，每30秒最多10次。',
            ],
        )
        with self.store.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO stock_research_cache VALUES('600519.SS','CNY',?,?, '')",
                (json.dumps(stale_cache, ensure_ascii=False), old_stamp),
            )
        fake_market = dict(
            symbol='600519.SS', currency='CNY',
            quote=dict(price=1525.0, date='2026-12-29', source=tencent_market.SOURCE),
            raw_history=[dict(date='2026-12-29', raw_close=1525.0)],
            raw_history_meta=dict(source=tencent_market.SOURCE, as_of='2026-12-29', fetched_at=FixedClock.at.isoformat()),
            source_attempts=[], errors=[],
        )
        with patch.object(stock_research_data, 'fetch_json', side_effect=AssertionError('no Yahoo direct')) as yahoo_http, \
                patch.object(stock_research_data, '_check_now', return_value=FixedClock.at), \
                patch('tencent_market.fetch_market', return_value=fake_market), \
                patch('dividend_discovery.candidates', return_value={}):
            stock_analysis.start_refresh(self.store, background=False, scheduled=True)

        yahoo_http.assert_not_called()
        with self.store.db() as db:
            saved = json.loads(db.execute("SELECT data FROM stock_research_cache WHERE symbol='600519.SS'").fetchone()[0])
        self.assertEqual(saved['deferred_modules'], ['company', 'financials', 'events'])
        self.assertFalse(any('公开新闻未取得' in e for e in saved['errors']))
        self.assertFalse(any('资讯与事件补充失败' in e for e in saved['errors']))
        self.assertEqual(saved['company']['name'], '合成白酒')
        self.assertEqual(len(saved['events']), 1)

    def test_us_stock_research_and_standalone_quote_use_offline_cache_without_yahoo_direct(self):
        # 1) Standalone US holding without broker quote recovers from offline public cache with 0 Yahoo HTTP calls.
        with self.store.db() as db:
            aid = self.store.account(db, '独立美股账户', 'USD')
            pid = self.store.insert_position(db, dict(
                account_id=aid, name='合成美股', symbol='SYNQ', quote_symbol='SYNQ',
                currency='USD', quantity=5, price=100.0, cost_basis=500.0,
                asset_class='equity', strategy='direct', region='US',
                provider='yahoo', quote_date='2026-12-20', quote_source='已存估值', sync_error='',
            ))
        chart_url = (
            'https://query1.finance.yahoo.com/v8/finance/chart/SYNQ'
            '?interval=1d&events=div,splits&period1=1600000000&period2=1800000000'
        )
        public.write_payload(
            chart_url,
            chart_with_dividends('SYNQ', 'USD', price=118.0, div_amount=1.2),
            fetched_at=FixedClock.at - timedelta(hours=2),
        )
        with patch.object(app, 'fetch_json', side_effect=AssertionError('no Yahoo direct')) as yahoo_http, \
                patch.object(app, 'fetch_fx_rates', return_value=('2026-12-29', {'USD': 7.0, 'HKD': 0.9}, '合成汇率')):
            results = app.sync_quotes(self.store, force_profiles=True, include_funds=False)
        yahoo_http.assert_not_called()
        with self.store.db() as db:
            row = dict(db.execute("SELECT price, quote_source, sync_error FROM positions WHERE id=?", (pid,)).fetchone())
        self.assertEqual((row['price'], row['sync_error']), (118.0, ''))
        self.assertIn('公开缓存', row['quote_source'])
        self.assertTrue(any(r.get('outcome') == 'cached' for r in results))

        # 2) US stock_research reads offline public cache with 0 direct Yahoo calls and 0 403 errors.
        with patch.object(stock_research_data, 'fetch_json', side_effect=AssertionError('no Yahoo direct')) as r_http:
            res = stock_research_data.fetch_research('SYNQ', 'USD')
        r_http.assert_not_called()
        self.assertTrue(res['coverage']['history'])
        self.assertFalse(any('403' in err for err in res['errors']))
        self.assertFalse(any('公开新闻未取得' in err for err in res['errors']))


if __name__ == '__main__':
    unittest.main()
