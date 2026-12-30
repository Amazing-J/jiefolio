from tests import support
"""Synthetic regression tests for cross-account stock price unification and bounded fallback."""
from contextlib import ExitStack
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import app
import collection_workflow
import connectors
import dividend_public_cache as public
import instrument_resolver
import portfolio_tools
import stock_research_data
import tencent_market
from multiuser_auth import MultiUserAuth, TenantRegistry
from tests.test_public_quote_recovery import chart


class FixedClock(datetime):
    at = datetime(2026, 12, 28, 8, 30, tzinfo=app.TZ)

    @classmethod
    def now(cls, tz=None):
        return cls.at.astimezone(tz)


def http_403(url):
    err = HTTPError(url, 403, 'Forbidden', {}, None)
    err.close()
    raise err


class StockPriceUnificationTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        FixedClock.at = datetime(2026, 12, 28, 8, 30, tzinfo=app.TZ)
        for mod in (app, connectors, public, portfolio_tools, stock_research_data, tencent_market, collection_workflow):
            self.stack.enter_context(patch.object(mod, 'datetime', FixedClock))
        self.stack.enter_context(patch.object(public, 'DEFAULT_ROOT', self.root / 'public'))
        self.stack.enter_context(patch.object(public, '_enqueue', side_effect=AssertionError('no new public queue')))
        self.stack.enter_context(patch.object(app.market_radar, 'refresh', return_value=[]))
        self.stack.enter_context(patch.object(app, 'YAHOO_DIRECT_ENABLED', True))
        self.stack.enter_context(patch.object(app, 'fetch_fx_rates',
            side_effect=lambda *a: (app.today(), {'USD': 7.0, 'HKD': 0.9}, '合成汇率')))
        self.store = self.make_store('owner')

    def make_store(self, name):
        store = support.ScheduledStore(self.root / f'{name}.db', seed=False)
        with store.db() as db:
            db.executemany(
                "INSERT INTO fx VALUES(?,?,?,'合成汇率','')",
                [(c, r, '2026-12-01') for c, r in [('CNY', 1.0), ('USD', 7.0), ('HKD', 0.9)]],
            )
        return store

    def apply_futu(self, store, account_name, external_id, stocks, *, cash_usd=1000.0, as_of=None):
        """Stage and apply a verified Futu snapshot on the snapshot's own day."""
        prev = FixedClock.at
        snap_dt = as_of or FixedClock.at
        FixedClock.at = snap_dt
        try:
            store.integrations.save('futu', {})
            with store.db() as db:
                aid = store.account(db, account_name, 'USD')
            day_str = snap_dt.date().isoformat()
            rows = [
                connectors.position(sym, qty, px, curr, day_str, name or sym, cls=cls, cost=cost)
                for sym, qty, px, curr, name, cls, cost in stocks
            ]
            rows.append(connectors.cash_position(cash_usd, 'USD', day_str))
            total_usd = sum(
                r['quantity'] * r['price'] * (1.0 if r['currency'] == 'USD' else (0.9 / 7.0 if r['currency'] == 'HKD' else 1.0 / 7.0))
                for r in rows
            )
            payload = dict(
                external_id=external_id,
                label='富途 · ' + external_id,
                as_of=snap_dt.isoformat(timespec='seconds'),
                positions=rows,
                complete=True,
                warnings=[],
                reported_total=round(total_usd, 4),
                report_currency='USD',
                activity=[],
            )
            ident = store.integrations.stage('futu', payload)
            store.integrations.apply(ident, aid, confirmed=True, auto_apply=True)
            return aid
        finally:
            FixedClock.at = prev

    def apply_schwab(self, store, account_name, external_id, stocks, *, cash_usd=500.0, as_of=None):
        prev = FixedClock.at
        snap_dt = as_of or FixedClock.at
        FixedClock.at = snap_dt
        try:
            store.integrations.save('schwab', {})
            with store.db() as db:
                aid = store.account(db, account_name, 'USD')
            day_str = snap_dt.date().isoformat()
            rows = [
                connectors.position(sym, qty, px, 'USD', day_str, name or sym, cls=cls, cost=cost)
                for sym, qty, px, name, cls, cost in stocks
            ]
            rows.append(connectors.cash_position(cash_usd, 'USD', day_str))
            total_usd = sum(r['quantity'] * r['price'] for r in rows)
            payload = dict(
                external_id=external_id,
                label='嘉信 · ' + external_id,
                as_of=snap_dt.isoformat(timespec='seconds'),
                positions=rows,
                complete=True,
                warnings=[],
                reported_total=round(total_usd, 4),
                report_currency='USD',
                activity=[],
            )
            ident = store.integrations.stage('schwab', payload)
            store.integrations.apply(ident, aid, confirmed=True, auto_apply=True)
            return aid
        finally:
            FixedClock.at = prev

    def apply_ths(self, store, account_name, external_id, stocks, *, cash_cny=5000.0, uploaded_at=None, as_of=None):
        prev = FixedClock.at
        snap_dt = as_of or FixedClock.at
        FixedClock.at = snap_dt
        try:
            store.integrations.save('ths_ledger', {})
            with store.db() as db:
                aid = store.account(db, account_name, 'CNY')
            day_str = snap_dt.date().isoformat()
            up_str = uploaded_at or snap_dt.strftime('%Y-%m-%d %H:%M:%S')
            rows = []
            mv_cny = 0.0
            for sym, qty, px, curr, name, cost in stocks:
                rows.append(connectors.position(sym, qty, px, curr, day_str, name or sym, cls='equity', cost=cost))
                mv_cny += qty * px * (0.9 if curr == 'HKD' else 1.0)
            rows.append(connectors.cash_position(cash_cny, 'CNY', day_str))
            total_cny = round(mv_cny + cash_cny, 4)
            payload = dict(
                external_id=external_id,
                label='同花顺账本 · ' + account_name,
                as_of=snap_dt.isoformat(timespec='seconds'),
                uploaded_at=up_str,
                verified_book=external_id,
                total_market_value=round(mv_cny, 4),
                positions=rows,
                complete=True,
                verified_cash_only=False,
                warnings=[],
                reported_total=total_cny,
                broker_valuation_total=total_cny,
                report_currency='CNY',
                activity=[],
            )
            ident = store.integrations.stage('ths_ledger', payload)
            store.integrations.apply(ident, aid, confirmed=True, auto_apply=True)
            return aid
        finally:
            FixedClock.at = prev

    def add_independent(self, store, account_name, symbol, currency, qty, price, quote_date, *,
                        quote_symbol=None, provider='yahoo', asset_class='equity', cost_basis=None, sync_error=''):
        with store.db() as db:
            aid = store.account(db, account_name, currency)
            pid = store.insert_position(db, dict(
                account_id=aid,
                name=f'合成-{symbol}',
                symbol=symbol,
                quote_symbol=quote_symbol or symbol,
                currency=currency,
                quantity=qty,
                price=price,
                cost_basis=cost_basis,
                asset_class=asset_class,
                strategy='direct',
                region='US' if currency == 'USD' else 'CN',
                provider=provider,
                quote_date=quote_date,
                quote_source='已存估值',
                sync_error=sync_error,
            ))
        return aid, pid

    def db_snapshot(self, store):
        with store.db() as db:
            return {
                t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')]
                for t in ('positions', 'ledger', 'snapshots', 'account_links', 'position_links')
            }

    def test_futu_orbt_and_ths_9990_unify_and_survive_independent_market_failure(self):
        # Tuesday 2026-11-10 08:30 CST: NY is Monday 2026-11-09 19:30 EST; HK has not yet opened (09:30).
        FixedClock.at = datetime(2026, 11, 10, 8, 30, tzinfo=app.TZ)
        with self.store.db() as db:
            db.execute("UPDATE fx SET as_of='2026-11-01'")
        snap_futu = datetime(2026, 11, 10, 8, 10, tzinfo=app.TZ)
        snap_ths = datetime(2026, 11, 10, 8, 15, tzinfo=app.TZ)
        futu_aid = self.apply_futu(
            self.store, '富途账户', 'F001',
            [('ORBT', 100, 152.5, 'USD', '星环虚构公司ADS', 'equity', 12000.0)],
            cash_usd=1000.0, as_of=snap_futu,
        )
        ths_aid = self.apply_ths(
            self.store, '同花顺国泰', 'fund_key:T001',
            [('9990.HK', 200, 144.2, 'HKD', '星环虚构公司-W', None)],
            cash_cny=5000.0, uploaded_at='2026-11-09 16:10:00', as_of=snap_ths,
        )
        _, grant_orbt = self.add_independent(
            self.store, '员工激励', 'ORBT', 'USD', 500, 110.0, '2026-11-02',
            cost_basis=45000.0, sync_error='Yahoo暂不可用：HTTP Error 403',
        )
        _, indep_hk = self.add_independent(
            self.store, '独立港股', 'HK.09990', 'HKD', 300, 98.0, '2026-11-02',
            quote_symbol='09990', cost_basis=28000.0, sync_error='Yahoo暂不可用：HTTP Error 403',
        )
        self.store.capture('2026-11-02')
        before_read = self.db_snapshot(self.store)

        # Phase 1: Zero forced sync — overview() unifies immediately and stays read-only.
        live = self.store.overview()
        self.assertEqual(self.db_snapshot(self.store), before_read)
        by_id = {p['id']: p for p in live['positions']}
        futu_orbt = next(p for p in live['positions'] if p['account_id'] == futu_aid and p['symbol'] == 'ORBT')
        ths_hk = next(p for p in live['positions'] if p['account_id'] == ths_aid and p['symbol'] == '9990.HK')

        # Same stock -> same unified price, distinct quantities -> distinct market values.
        # Real market date at 2026-11-10 08:30 CST is Monday 2026-11-09 (never forged 2026-11-10).
        self.assertEqual((futu_orbt['price'], by_id[grant_orbt]['price']), (152.5, 152.5))
        self.assertEqual((futu_orbt['native_value'], by_id[grant_orbt]['native_value']), (15250.0, 76250.0))
        self.assertEqual((futu_orbt['quote_date'], by_id[grant_orbt]['quote_date']), ('2026-11-09', '2026-11-09'))
        self.assertEqual(by_id[grant_orbt]['sync_error'], '')
        self.assertIn('同账券商有效价', by_id[grant_orbt]['quote_source'])
        self.assertIn('富途 OpenD', by_id[grant_orbt]['quote_source'])
        self.assertIn('快照读取 2026-11-10 08:10', by_id[grant_orbt]['quote_source'])

        # 9990.HK uses THS upload date 2026-11-09 (NOT read date 2026-11-10) and never mixes with ORBT USD.
        self.assertEqual((ths_hk['price'], by_id[indep_hk]['price']), (144.2, 144.2))
        self.assertAlmostEqual(ths_hk['native_value'], 28840.0, places=6)
        self.assertAlmostEqual(by_id[indep_hk]['native_value'], 43260.0, places=6)
        self.assertEqual((ths_hk['quote_date'], by_id[indep_hk]['quote_date']), ('2026-11-09', '2026-11-09'))
        self.assertEqual(by_id[indep_hk]['sync_error'], '')
        self.assertIn('账本上传 2026-11-09 16:10', by_id[indep_hk]['quote_source'])
        self.assertIn('快照读取 2026-11-10 08:15', by_id[indep_hk]['quote_source'])

        # Totals, categories, exposure, allocation views, and data status all agree.
        expected_total = (
            (100 + 500) * 152.5 * 7.0
            + 1000.0 * 7.0
            + (200 + 300) * 144.2 * 0.9
            + 5000.0
        )
        self.assertAlmostEqual(live['total'], expected_total, places=4)
        self.assertAlmostEqual(live['allocation_total'], expected_total, places=4)
        self.assertAlmostEqual(live['exposure_allocation']['total'], expected_total, places=4)
        self.assertEqual(live['health']['errors'], 0)
        self.assertEqual(live['asset_update_summary']['status'], 'ready')
        # Snapshot dates stay separated from exchange market quote dates.
        by_src = {s['account']: s for s in live['asset_update_summary']['sources'] if s.get('account')}
        # A reused mark belongs to Monday's market, while the underlying
        # broker observation was collected in Shanghai on Tuesday morning.
        for owner, observed in [('员工激励',snap_futu),('独立港股',snap_ths)]:
            source=by_src[owner]
            self.assertEqual(source['market_reference_date_max'], '2026-11-09')
            self.assertEqual(source['broker_snapshot_date_min'], observed.date().isoformat())
            self.assertEqual(source['broker_snapshot_date_max'], observed.date().isoformat())
        self.assertIsNone(by_src['员工激励']['quote_date_max'])
        self.assertIsNone(by_src['独立港股']['quote_date_max'])
        self.assertIsNone(live['asset_update_summary']['quote_date_max'])

        # Broker reconciliation evidence remains verified.
        statuses, _ = collection_workflow.broker_status(self.store, live)
        self.assertEqual(statuses[futu_aid]['outcome'], 'verified')
        self.assertEqual(statuses[ths_aid]['outcome'], 'verified')

        # A market refresh still runs. Failed requests must not replace verified prices or holdings.
        with patch.object(app, 'fetch_json', side_effect=http_403) as fetch:
            results = app.sync_quotes(self.store, force_profiles=True)
            self.assertTrue(any('ORBT?interval' in call.args[0] for call in fetch.call_args_list))
            self.assertTrue(any(r.get('scope') == 'profile' and not r['ok'] for r in results))
        reused = [r for r in results if r.get('outcome') == 'broker_reused']
        self.assertEqual(len(reused), 2)
        self.assertTrue(all(r['ok'] is True for r in reused))

        with self.store.db() as db:
            g_row = dict(db.execute('SELECT * FROM positions WHERE id=?', (grant_orbt,)).fetchone())
            h_row = dict(db.execute('SELECT * FROM positions WHERE id=?', (indep_hk,)).fetchone())
            # Shares, cost_basis, and historical snapshot preserved.
            self.assertEqual((g_row['quantity'], g_row['cost_basis'], g_row['price'], g_row['sync_error']),
                             (500.0, 45000.0, 152.5, ''))
            self.assertEqual((h_row['quantity'], h_row['cost_basis'], h_row['price'], h_row['sync_error']),
                             (300.0, 28000.0, 144.2, ''))
            self.assertEqual(
                db.execute("SELECT total FROM snapshots WHERE date='2026-11-02'").fetchone()[0],
                {r[0]: r[1] for r in before_read['snapshots']}['2026-11-02'],
            )
            # Watchlist & resolver paths also reuse verified broker prices with zero Yahoo calls.
            self.store.tools.save_watch(dict(
                name='ORBT自选', symbol='ORBT', currency='USD', provider='yahoo',
                asset_class='equity', strategy='direct', region='US', target_price=160,
            ), db=db)
        with patch.object(app, 'fetch_json', side_effect=http_403) as fetch:
            resolved = instrument_resolver._quote(self.store, 'stock', 'ORBT', 'USD')
            fetch.assert_not_called()
        self.assertEqual(resolved[:2], (152.5, '2026-11-09'))

    def test_order_independence_and_multi_source_conflict_resolution(self):
        # Order A vs Order B: same date + same timestamp -> US native Schwab beats Futu regardless of creation order.
        t_same = datetime(2026, 12, 27, 16, 0, tzinfo=app.TZ)
        winners = []
        for idx, order in enumerate([('futu', 'schwab'), ('schwab', 'futu')]):
            st = self.make_store(f'order_{idx}')
            for broker in order:
                if broker == 'futu':
                    self.apply_futu(st, '富途', 'F1', [('VOO', 10, 540.0, 'USD', 'VOO', 'equity', None)], as_of=t_same)
                else:
                    self.apply_schwab(st, '嘉信', 'S1', [('VOO', 5, 542.5, 'VOO', 'equity', None)], as_of=t_same)
            self.add_independent(st, '独立', 'VOO', 'USD', 2, 500.0, '2026-12-20')
            ps = [p for p in st.overview()['positions'] if p['symbol'] == 'VOO']
            self.assertEqual({p['price'] for p in ps}, {542.5})
            winners.append({p['quote_date'] for p in ps})
        self.assertEqual(winners[0], winners[1])

        # Same date, different timestamps -> newer observation wins (Futu 17:30 beats Schwab 10:00).
        st_ts = self.make_store('ts_order')
        self.apply_schwab(st_ts, '嘉信', 'S2', [('NVDA', 5, 130.0, 'NVDA', 'equity', None)],
                          as_of=datetime(2026, 12, 27, 10, 0, tzinfo=app.TZ))
        self.apply_futu(st_ts, '富途', 'F2', [('NVDA', 8, 134.5, 'USD', 'NVDA', 'equity', None)],
                        as_of=datetime(2026, 12, 27, 17, 30, tzinfo=app.TZ))
        self.assertEqual({p['price'] for p in st_ts.overview()['positions'] if p['symbol'] == 'NVDA'}, {134.5})

        # THS uses uploaded_at (15:30), NOT later MCP read as_of (18:00), against Futu 16:30 on same day.
        st_hk = self.make_store('hk_ts')
        self.apply_ths(st_hk, '同花顺', 'fund_key:T2', [('9990.HK', 100, 140.0, 'HKD', '示例', None)],
                       uploaded_at='2026-12-27 15:30:00', as_of=datetime(2026, 12, 27, 18, 0, tzinfo=app.TZ))
        self.apply_futu(st_hk, '富途', 'F3', [('9990.HK', 100, 143.0, 'HKD', '示例', 'equity', None)],
                        as_of=datetime(2026, 12, 27, 16, 30, tzinfo=app.TZ))
        self.assertEqual({p['price'] for p in st_hk.overview()['positions'] if p['symbol'] == '9990.HK'}, {143.0})

        # Newer market quote beats stale broker snapshot without mutating broker DB row.
        st_stale = self.make_store('stale_broker')
        self.apply_futu(st_stale, '富途', 'F4', [('AAPL', 10, 210.0, 'USD', 'AAPL', 'equity', None)],
                        as_of=datetime(2026, 12, 20, 16, 0, tzinfo=app.TZ))
        _, indep = self.add_independent(st_stale, '独立', 'AAPL', 'USD', 3, 215.0, '2026-12-24')
        with patch.object(app, 'fetch_json', return_value=chart('AAPL', age=4, price=230.0)):
            app.sync_quotes(st_stale)
        live = st_stale.overview()
        self.assertEqual({p['price'] for p in live['positions'] if p['symbol'] == 'AAPL'}, {230.0})
        with st_stale.db() as db:
            futu_db_px = db.execute("SELECT price FROM positions WHERE symbol='AAPL' AND id!=?", (indep,)).fetchone()[0]
        self.assertEqual(futu_db_px, 210.0)

    def test_stale_ths_upload_and_isolation_boundaries(self):
        # THS uploaded 10 days ago (2026-12-18) but read today (2026-12-28) -> real date is 2026-12-18 (stale!).
        self.apply_ths(
            self.store, '同花顺旧本', 'fund_key:OLD',
            [('9990.HK', 100, 120.0, 'HKD', '星环虚构公司-W', None)],
            uploaded_at='2026-12-18 15:30:00', as_of=datetime(2026, 12, 28, 8, 10, tzinfo=app.TZ),
        )
        _, indep_hk = self.add_independent(self.store, '独立港股', '9990.HK', 'HKD', 50, 138.0, '2026-12-26')
        # Manual protected position & mismatched class/currency/fund must never be touched.
        _, manual_pid = self.add_independent(self.store, '手工账户', '9990.HK', 'HKD', 20, 88.0, '2026-12-01', provider='manual')
        _, fund_pid = self.add_independent(self.store, '基金账户', '600519', 'CNY', 100, 1.5, '2026-12-26',
                                           provider='fund_nav', asset_class='other')
        _, bad_class = self.add_independent(self.store, '错类账户', 'SYNQ-A', 'USD', 10, 50.0, '2026-12-20',
                                            quote_symbol='SYNQ')
        self.apply_ths(
            self.store, '同花顺A股', 'fund_key:A1',
            [('600519.SS', 10, 1550.0, 'CNY', '贵州茅台', None)],
            uploaded_at='2026-12-28 08:00:00', as_of=datetime(2026, 12, 28, 8, 15, tzinfo=app.TZ),
        )
        _, indep_a = self.add_independent(self.store, '独立A股', 'SH.600519', 'CNY', 5, 1400.0, '2026-12-10',
                                          quote_symbol='600519.SH')

        # Stale THS (2026-12-18) must NOT overwrite newer independent 9990.HK (2026-12-26);
        # fresh THS 600519.SS unifies independent SH.600519 without touching fund_nav 600519 or manual 9990.HK.
        with patch.object(app, 'fetch_json', side_effect=http_403):
            app.sync_quotes(self.store, include_funds=False)
        live = self.store.overview()
        by_id = {p['id']: p for p in live['positions']}
        self.assertEqual(by_id[indep_hk]['price'], 138.0)
        self.assertEqual(by_id[indep_hk]['quote_date'], '2026-12-26')
        self.assertEqual(by_id[manual_pid]['price'], 88.0)
        self.assertEqual(by_id[fund_pid]['price'], 1.5)
        self.assertEqual(by_id[indep_a]['price'], 1550.0)
        self.assertEqual(by_id[indep_a]['sync_error'], '')
        self.assertTrue(by_id[bad_class]['sync_error'])

    def test_invalid_zero_or_future_price_ignored_and_missing_marks_stale_without_zeroing(self):
        _, valid_pid = self.add_independent(self.store, '甲', 'MSFT', 'USD', 10, 420.0, '2026-12-26')
        _, bad_zero = self.add_independent(self.store, '乙', 'MSFT', 'USD', 5, 0.0, '2026-12-28')
        _, bad_future = self.add_independent(self.store, '丙', 'MSFT', 'USD', 5, 999.0, '2026-12-28')
        _, orphan = self.add_independent(self.store, '孤立', 'ORPH', 'USD', 4, 77.5, '2026-12-10')
        with self.store.db() as db:
            db.execute("UPDATE positions SET quote_date='2099-01-01' WHERE id=?", (bad_future,))

        live = self.store.overview()
        by_id = {p['id']: p for p in live['positions']}
        # Valid 420 wins over zero and future-dated rows; orphan preserves 77.5 and is marked stale.
        for pid in (valid_pid, bad_zero, bad_future):
            self.assertEqual(by_id[pid]['price'], 420.0)
            self.assertEqual(by_id[pid]['quote_date'], '2026-12-26')
        self.assertEqual(by_id[orphan]['price'], 77.5)
        self.assertEqual(by_id[orphan]['quote_status'], 'stale')

        with patch.object(app, 'fetch_json', side_effect=http_403):
            app.sync_quotes(self.store)
        after = {p['id']: p for p in self.store.overview()['positions']}
        self.assertEqual(after[orphan]['price'], 77.5)
        self.assertEqual(after[orphan]['quote_status'], 'error')
        self.assertIn('403', after[orphan]['sync_error'])

    def test_yahoo_timeout_circuit_breaker_and_fallback_recovery(self):
        # Broker-covered ORBT + 6 uncovered US stocks (Yahoo timeouts) + A-share (Tencent backup) + HK (public cache).
        self.apply_futu(
            self.store, '富途', 'F10',
            [('ORBT', 10, 150.0, 'USD', 'ORBT', 'equity', None)],
            as_of=datetime(2026, 12, 27, 16, 0, tzinfo=app.TZ),
        )
        _, orbt_indep = self.add_independent(self.store, '独立美股', 'ORBT', 'USD', 20, 120.0, '2026-12-10')
        uncovered = [
            self.add_independent(self.store, f'美股{i}', f'TMO{i}', 'USD', 1, 50.0 + i, '2026-12-10')[1]
            for i in range(6)
        ]
        _, a_share = self.add_independent(self.store, '独立A股', '600519.SS', 'CNY', 2, 1400.0, '2026-12-10')
        _, hk_cached = self.add_independent(self.store, '独立港股', '1234.HK', 'HKD', 10, 10.0, '2026-12-10')

        # Publish valid public cache for 1234.HK (Thursday 2026-12-24, last session before Christmas).
        cache_url = (
            'https://query1.finance.yahoo.com/v8/finance/chart/1234.HK'
            '?interval=1d&events=div,splits&period1=1600000000&period2=1800000000'
        )
        public.write_payload(cache_url, chart('1234.HK', age=4, price=15.5))

        calls = []

        def timeout_yahoo(url):
            calls.append(url)
            raise TimeoutError('synthetic Yahoo timed out')

        tencent_reply = dict(
            symbol='600519.SS', currency='CNY', price=1610.0, date='2026-12-28',
            timestamp='2026-12-28T08:00:00+08:00', name='贵州茅台',
            source=tencent_market.SOURCE, source_url='https://qt.gtimg.cn/q=sh600519', price_basis='raw',
        )
        with patch.object(app, 'fetch_json', side_effect=timeout_yahoo), \
                patch.object(tencent_market, 'fetch_quote', return_value=tencent_reply) as tencent_mock:
            app.sync_quotes(self.store)

        # Circuit breaker trips after 2 timed-out symbols (2 symbols * 2 hosts = 4 Yahoo calls, NOT 16+).
        self.assertLessEqual(len(calls), 4)
        self.assertFalse(any('ORBT' in u for u in calls))
        tencent_mock.assert_called_once()

        live = {p['id']: p for p in self.store.overview()['positions']}
        self.assertEqual((live[orbt_indep]['price'], live[orbt_indep]['sync_error']), (150.0, ''))
        self.assertEqual((live[a_share]['price'], live[a_share]['sync_error']), (1610.0, ''))
        self.assertEqual((live[hk_cached]['price'], live[hk_cached]['sync_error']), (15.5, ''))
        for idx, pid in enumerate(uncovered):
            self.assertEqual(live[pid]['price'], 50.0 + idx)
            self.assertTrue(live[pid]['sync_error'])

        # When Yahoo recovers later, uncovered stocks recover and clear sync_error.
        with patch.object(app, 'fetch_json', side_effect=lambda u: chart(u.split('/chart/')[1].split('?')[0], age=4, price=88.0)):
            app.sync_quotes(self.store)
        recovered = {p['id']: p for p in self.store.overview()['positions']}
        for pid in uncovered:
            self.assertEqual((recovered[pid]['price'], recovered[pid]['sync_error']), (88.0, ''))

    def test_single_broker_failure_does_not_block_siblings_or_infinite_retry(self):
        FixedClock.at = FixedClock.at.replace(hour=9, minute=5)
        # Set up 3 broker accounts: TOS (raises unexpected OSError), Futu (offline), THS (succeeds).
        futu_aid = self.apply_futu(
            self.store, '富途', 'F99',
            [('ORBT', 10, 150.0, 'USD', 'ORBT', 'equity', None)],
            as_of=datetime(2026, 12, 27, 16, 0, tzinfo=app.TZ),
        )
        ths_aid = self.apply_ths(
            self.store, '同花顺', 'fund_key:T99',
            [('9990.HK', 100, 140.0, 'HKD', '星环虚构公司-W', None)],
            uploaded_at='2026-12-27 15:30:00', as_of=datetime(2026, 12, 27, 16, 0, tzinfo=app.TZ),
        )
        _, indep_hk = self.add_independent(self.store, '独立港股', '9990.HK', 'HKD', 50, 110.0, '2026-12-10')
        with self.store.db() as db:
            tos_aid = self.store.account(db, '嘉信桌面', 'USD')
            db.execute("INSERT INTO account_links VALUES('tos','999',?,1,NULL)", (tos_aid,))
            self.store.put_setting(db, 'legacy_binding_tos', dict(
                enabled=True, provider='tos', account_id=tos_aid, client_account_id='999', device_id='dev1'))

        ths_fresh = dict(
            external_id='fund_key:T99', label='同花顺账本 · 同花顺',
            as_of=FixedClock.at.isoformat(timespec='seconds'),
            uploaded_at='2026-12-28 08:15:00', verified_book='fund_key:T99',
            total_market_value=14800.0 * 0.9,
            positions=[
                connectors.position('9990.HK', 100, 148.0, 'HKD', '2026-12-28', '星环虚构公司-W', cls='equity'),
                connectors.cash_position(5000.0, 'CNY', '2026-12-28'),
            ],
            complete=True, verified_cash_only=False, warnings=[],
            reported_total=round(14800.0 * 0.9 + 5000.0, 4),
            broker_valuation_total=round(14800.0 * 0.9 + 5000.0, 4),
            report_currency='CNY', activity=[],
        )
        with patch('schwab_integration.start_sync', side_effect=OSError('unexpected desktop crash')), \
                patch.object(self.store.integrations, 'fetch_futu', side_effect=connectors.ConnectorError('OpenD offline')), \
                patch.object(self.store.integrations, 'fetch_ths_ledger', return_value=[ths_fresh]), \
                patch.object(app, 'fetch_json', side_effect=http_403):
            self.assertTrue(app.daily_update(self.store, FixedClock.at))
            # Bounded retry: not before 60m, once at 60m, never again at 120m.
            self.assertFalse(app.daily_update(self.store, FixedClock.at + timedelta(minutes=59)))
            FixedClock.at += timedelta(hours=1)
            self.assertTrue(app.daily_update(self.store, FixedClock.at))
            self.assertFalse(app.daily_update(self.store, FixedClock.at + timedelta(hours=1)))

        state = self.store.overview()
        self.assertEqual(state['settings']['daily_update_status']['outcome'], 'partial')
        by_id = {p['id']: p for p in state['positions']}
        # Independent 9990.HK updated cleanly from THS despite TOS + Futu failures.
        self.assertEqual((by_id[indep_hk]['price'], by_id[indep_hk]['sync_error']), (148.0, ''))
        # Real Futu sync failure remains visible on Futu account.
        futu_pos = next(p for p in state['positions'] if p['account_id'] == futu_aid and p['symbol'] == 'ORBT')
        self.assertIn('OpenD offline', futu_pos['sync_error'])

    def test_bond_etf_unifies_across_accounts_and_tenants_remain_isolated(self):
        # Listed bond ETF (asset_class='bond' / 'short_bond', provider='yahoo') unifies across accounts.
        self.apply_schwab(
            self.store, '嘉信', 'S_ETF',
            [('SGOV', 100, 100.45, 'iShares 0-3 Month Treasury ETF', 'bond', 10000.0)],
            as_of=datetime(2026, 12, 27, 16, 0, tzinfo=app.TZ),
        )
        _, indep_etf = self.add_independent(
            self.store, '独立短债', 'SGOV', 'USD', 50, 99.80, '2026-12-10', asset_class='short_bond',
        )
        with patch.object(app, 'fetch_json', side_effect=http_403) as fetch:
            app.sync_quotes(self.store)
            fetch.assert_not_called()
        self.assertEqual(
            next(p for p in self.store.overview()['positions'] if p['id'] == indep_etf)['price'],
            100.45,
        )

        # Secondary tenant cannot read or reuse primary tenant's verified broker prices.
        auth = MultiUserAuth(self.root / 'auth.db')
        auth.provision_primary('alpha', support.PASSWORD)
        support.open_registration(auth)
        other = TenantRegistry(auth, self.store).for_user({'id': auth.register('bravo', 'synthetic-pass-123')})
        with other.db() as db:
            db.executemany(
                "INSERT OR REPLACE INTO fx VALUES(?,?,?,'合成汇率','')",
                [(c, r, '2026-12-01') for c, r in [('CNY', 1.0), ('USD', 7.0), ('HKD', 0.9)]],
            )
        _, other_etf = self.add_independent(other, '他人账户', 'SGOV', 'USD', 10, 99.10, '2026-12-10')
        self.assertEqual(
            next(p for p in other.overview()['positions'] if p['id'] == other_etf)['price'],
            99.10,
        )
        with patch.object(app, 'fetch_json', side_effect=http_403):
            app.sync_quotes(other)
        row = next(p for p in other.overview()['positions'] if p['id'] == other_etf)
        self.assertEqual(row['price'], 99.10)
        self.assertIn('403', row['sync_error'])

    def test_old_or_failed_broker_never_short_circuits_yahoo_or_beats_healthy_quote(self):
        # 1) 4-day-old THS unchanged upload (Fri 2026-11-06) must NOT block Tue 2026-11-10 Yahoo close.
        FixedClock.at = datetime(2026, 11, 6, 18, 0, tzinfo=app.TZ)
        st = self.make_store('no_short_circuit')
        with st.db() as db:
            db.execute("UPDATE fx SET as_of='2026-11-01'")
        self.apply_ths(
            st, '海通', 'fund_key:T_OLD',
            [('9990.HK', 100, 110.0, 'HKD', '星环虚构公司-W', None)],
            uploaded_at='2026-11-06 15:30:00', as_of=FixedClock.at,
        )
        _, ind_hk = self.add_independent(st, '独立港股', '9990.HK', 'HKD', 50, 110.0, '2026-11-06')
        FixedClock.at = datetime(2026, 11, 10, 18, 0, tzinfo=app.TZ)
        with patch.object(app, 'fetch_json', return_value=chart('9990.HK', age=0, price=124.0)):
            app.sync_quotes(st, refresh_accounts=False)
        hk_rows = [p for p in st.overview()['positions'] if p['symbol'] == '9990.HK']
        self.assertEqual({(p['price'], p['quote_date']) for p in hk_rows}, {(124.0, '2026-11-10')})

        # 2) Failed broker (has_error=True) on same day must NOT beat healthy direct Yahoo quote or clear standalone error.
        FixedClock.at = datetime(2026, 11, 10, 18, 0, tzinfo=app.TZ)
        st_err = self.make_store('errored_broker')
        with st_err.db() as db:
            db.execute("UPDATE fx SET as_of='2026-11-01'")
        futu_aid = self.apply_futu(
            st_err, '富途', 'F_ERR',
            [('ORBT', 10, 111.0, 'USD', 'ORBT', 'equity', None)],
            as_of=FixedClock.at,
        )
        _, ind_orbt = self.add_independent(st_err, '独立美股', 'ORBT', 'USD', 5, 129.0, '2026-11-09')
        with st_err.db() as db:
            db.execute("UPDATE positions SET quote_source='Yahoo Finance（非官方接入，可能延迟）' WHERE id=?", (ind_orbt,))
            st_err.integrations._save_account_update(db, 'futu', futu_aid, 'failed', 'OpenD 读取失败')
        orbt_rows = [p for p in st_err.overview()['positions'] if p['symbol'] == 'ORBT']
        self.assertEqual({p['price'] for p in orbt_rows}, {129.0})
        self.assertIn('OpenD 读取失败', next(p for p in orbt_rows if p['account_id'] == futu_aid)['sync_error'])

    def test_weekend_and_morning_market_dates_never_fabricate_future_or_weekend_quotes(self):
        # Saturday 2026-11-14 12:00 CST Futu sync must clamp quote_date to Friday 2026-11-13.
        FixedClock.at = datetime(2026, 11, 14, 12, 0, tzinfo=app.TZ)
        st = self.make_store('weekend_guard')
        with st.db() as db:
            db.execute("UPDATE fx SET as_of='2026-11-01'")
        self.apply_futu(
            st, '富途周末', 'F_SAT',
            [('ORBT', 10, 128.0, 'USD', 'ORBT', 'equity', None)],
            as_of=FixedClock.at,
        )
        _, ind_pid = self.add_independent(st, '独立美股', 'ORBT', 'USD', 5, 120.0, '2026-11-12')
        with patch.object(app, 'fetch_json', side_effect=http_403):
            app.sync_quotes(st, refresh_accounts=False)
        for row in [p for p in st.overview()['positions'] if p['symbol'] == 'ORBT']:
            self.assertEqual(row['quote_date'], '2026-11-13')
            self.assertLess(date.fromisoformat(row['quote_date']).weekday(), 5)
        self.assertEqual(next(p for p in st.overview()['positions'] if p['id'] == ind_pid)['price'], 128.0)

        # Tuesday 2026-11-10 08:00 CST (NY Monday 19:00 EST) must clamp US quote_date to Monday 2026-11-09.
        FixedClock.at = datetime(2026, 11, 10, 8, 0, tzinfo=app.TZ)
        st2 = self.make_store('morning_ny_guard')
        with st2.db() as db:
            db.execute("UPDATE fx SET as_of='2026-11-01'")
        self.apply_futu(
            st2, '富途早盘', 'F_AM',
            [('ORBT', 10, 127.0, 'USD', 'ORBT', 'equity', None)],
            as_of=FixedClock.at,
        )
        self.add_independent(st2, '独立美股', 'ORBT', 'USD', 5, 115.0, '2026-11-06')
        with patch.object(app, 'fetch_json', side_effect=http_403):
            app.sync_quotes(st2, refresh_accounts=False)
        for row in [p for p in st2.overview()['positions'] if p['symbol'] == 'ORBT']:
            self.assertEqual(row['quote_date'], '2026-11-09')


if __name__ == '__main__':
    unittest.main()
