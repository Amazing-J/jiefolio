from tests import support
"""Independent ledgers and provider fixtures; no real portfolio/network writes."""
import copy
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, today
import bond_market
import fund_discovery as d


def market_html(dt=None):
    return '''<table><tr><th>DATE(%)</th><th>3<!--x-->月</th><th>6月</th><th>1年</th><th>3年</th><th>5年</th><th>7年</th><th>10年</th><th>30年</th></tr>
    <tr><td>ChinaBond Government Bond Yield Curve</td><!-- <td>999</td> --><td>1.1</td><td>1.2</td><td>1.3</td><td>1.5</td><td>1.6</td><td>1.7</td><td>1.8</td><td>2.2</td></tr>
    <tr><td>ChinaBond CP&amp;Note Yield Curve (AAA)</td><td>1.5</td><td>1.6</td><td>1.7</td><td>1.9</td><td>2</td><td>2.1</td><td>2.2</td><td></td></tr></table>'''.replace('DATE', dt or today())


def fund(code='990001', name='合成短债A', category='short_bond', growth=.0001):
    end = date.fromisoformat(today())
    history = []
    nav = 1
    for offset in range(1200, -1, -1):
        day = end-timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        nav *= 1+growth
        history.append(dict(date=day.isoformat(), nav=nav, cash_dividend=0))
    return dict(code=code, name=name, category=category, classification_verified=True,
                currency='CNY', nav_history=history, fees={}, disclosures=['测试资料'],
                source_url=f'https://fundf10.eastmoney.com/jbgk_{code}.html')


class BondMarketTests(unittest.TestCase):
    def test_parse_explicit_tenors_and_spreads_not_comment_values(self):
        result = bond_market.parse_curve(market_html(), today())
        self.assertTrue(result['available'])
        values = {x['label']: x['value'] for x in result['items']}
        self.assertAlmostEqual(values['1年国债'], 1.3)
        self.assertAlmostEqual(values['10年－1年期限利差'], 50)
        self.assertAlmostEqual(values['AAA票据－国债（3年）'], 40)

    def test_missing_or_future_or_nonfinite_curve_is_rejected(self):
        for html in ('<table></table>', market_html('2999-01-01'), market_html().replace('<td>1.3</td>', '<td>nan</td>')):
            with self.assertRaises(ValueError):
                bond_market.parse_curve(html, today())


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = support.ScheduledStore(self.root/'a.sqlite3')
        self.funds = [fund('990001'), fund('990002', '合成第二短债A', growth=.00012), fund('990003', '合成第三短债A', growth=.00008)]

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, store=None, funds=None):
        store = store or self.store
        with store.db() as db:
            for f in funds or self.funds:
                db.execute('INSERT OR REPLACE INTO fund_discovery_cache VALUES(?,?,?,?)', (f['code'], json.dumps(f), today(), ''))

    def digest(self):
        with self.store.db() as db:
            return {t: [tuple(r) for r in db.execute('SELECT * FROM '+t)]
                    for t in ('positions', 'ledger', 'snapshots', 'monthly_archives', 'settings')}

    def test_empty_state_and_read_only_summary(self):
        before = self.digest()
        empty = d.summary(self.store, 'short_bond')
        self.assertEqual(empty['items'], [])
        self.assertFalse(empty['initialized'])
        self.save()
        result = d.summary(self.store, 'short_bond')
        self.assertEqual(len(result['items']), 3)
        self.assertNotIn('nav_history', result['items'][0])
        self.assertEqual(self.digest(), before)

    def test_share_classes_one_vote_and_unknowns_visible(self):
        self.save(funds=self.funds+[fund('990004', '合成短债C'), {**fund('990005', '未确认短债A'), 'classification_verified': False}])
        result = d.summary(self.store, 'short_bond')
        self.assertEqual(len(result['items']), 3)
        row = next(f for f in result['items'] if f['code']=='990001')
        self.assertEqual({f['code'] for f in row['share_classes']}, {'990001', '990004'})
        self.assertEqual(row['peer_count'], 3)
        self.assertEqual(len(result['unranked']), 1)

    def test_four_categories_and_true_windows_do_not_substitute(self):
        self.save(funds=self.funds+[fund('990010', '合成固收加A', 'fixed_plus'),
                                   fund('990011', '合成债指A', 'bond_index')])
        result = d.summary(self.store, window_years='3')
        self.assertEqual(set(result['categories']), {'short_bond', 'intermediate_bond', 'fixed_plus', 'bond_index'})
        self.assertEqual(result['window_years'], 3)
        self.assertTrue(result['model_version'].endswith(':3y'))
        self.assertEqual(len(result['items']), 3)
        index = next(f for f in result['unranked'] if f['category']=='bond_index')
        self.assertIsNone(index['score'])
        self.assertIsNotNone(index['metrics']['window_return'])
        five = d.summary(self.store, window_years=5)
        self.assertEqual(five['items'], [])
        self.assertIsNone(five['as_of'])
        self.assertEqual(five['metadata']['category_windows'], {})
        self.assertTrue(all(f['metrics']['window_return'] is None for f in five['unranked']))
        self.assertTrue(all(f['metrics']['return_1y'] is not None for f in five['unranked']))
        for value in (True, 0, 2, '3.0', 'abc'):
            with self.assertRaises(ValueError):
                d.summary(self.store, window_years=value)

    def test_comparison_dates_use_only_scored_category_windows(self):
        earlier = copy.deepcopy(self.funds)
        for f in earlier:
            f['nav_history'] = f['nav_history'][:-2]
        index = fund('990004', '合成债指A', 'bond_index')
        pending = {**fund('990005', '合成待核验短债A'), 'nav_history': index['nav_history'][-50:]}
        self.save(funds=earlier+[index, pending])

        result = d.summary(self.store)
        basis = result['items'][0]['factor_basis']
        short_period = dict(start=basis['start'], end=basis['end'])
        self.assertEqual(short_period['end'], earlier[0]['nav_history'][-1]['date'])
        self.assertGreater(index['nav_history'][-1]['date'], short_period['end'])
        self.assertEqual(result['as_of'], short_period['end'])
        self.assertEqual(result['metadata']['category_windows'], {'short_bond': short_period})
        index_result = d.summary(self.store, 'bond_index')
        self.assertIsNone(index_result['as_of'])
        self.assertEqual(index_result['metadata']['category_windows'], {})

        self.save(funds=[fund(f'99001{i}', f'合成中长期纯债{i}A', 'intermediate_bond') for i in range(3)])
        result = d.summary(self.store)
        self.assertIsNone(result['as_of'])
        self.assertEqual(result['metadata']['category_windows']['short_bond'], short_period)
        self.assertEqual(result['metadata']['category_windows']['intermediate_bond']['end'], index['nav_history'][-1]['date'])

    def test_failed_refresh_does_not_relabel_comparison_dates(self):
        self.save()
        completed = '2025-01-01T10:00:00+08:00'
        attempt = '2026-11-17T10:00:00+08:00'
        d._state(self.store, updated_at=completed)
        before = d.summary(self.store)
        with patch.object(d, 'now', return_value=attempt), patch('bond_fund_data.discover', side_effect=ValueError('catalog offline')):
            d.start_refresh(self.store, fetcher=lambda url: market_html(), background=False)
        after = d.summary(self.store)
        self.assertEqual(after['last_attempt_at'], attempt)
        self.assertEqual(after['updated_at'], completed)
        self.assertEqual(after['as_of'], before['as_of'])
        self.assertEqual(after['metadata']['category_windows'], before['metadata']['category_windows'])
        self.assertIn('catalog offline', after['error'])

    def test_ranking_history_is_frozen_only_on_refresh_and_peers_must_match(self):
        earlier = copy.deepcopy(self.funds)
        cut = (date.fromisoformat(today())-timedelta(days=7)).isoformat()
        for f in earlier:
            f['nav_history'] = [p for p in f['nav_history'] if p['date'] <= cut]
        self.save(funds=earlier)
        self.assertTrue(all(f['rank_change']['status']=='new' for f in d.summary(self.store)['items']))
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM fund_discovery_runs').fetchone()[0], 0)
        d._freeze_runs(self.store)
        d._freeze_runs(self.store)
        with self.store.db() as db:
            count = db.execute('SELECT count(*) FROM fund_discovery_runs').fetchone()[0]
        self.assertEqual(count, 2)  # True 1y and 3y, not an invented 5y result.
        self.save()
        result = d.summary(self.store)
        self.assertTrue(all(f['rank_change']['status']=='same' for f in result['items']))
        d.summary(self.store, window_years=3)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM fund_discovery_runs').fetchone()[0], count)
        self.save(funds=[fund('990004', '新母基金A')])
        self.assertTrue(all(f['rank_change']['status']=='incomparable' for f in d.summary(self.store)['items']))

    def test_model_changes_do_not_show_movement(self):
        self.save()
        ranked = d.summary(self.store)['items']
        record = d._run_records(ranked, 1)[0]
        record['as_of'] = (date.fromisoformat(today())-timedelta(days=7)).isoformat()
        record['model_version'] = 'old-model'
        with self.store.db() as db:
            db.execute('INSERT INTO fund_discovery_runs(category,window_years,as_of,model_version,universe_digest,fingerprint,data,created_at) VALUES(?,?,?,?,?,?,?,?)',
                       ('short_bond', 1, record['as_of'], 'old-model', record['universe_digest'], 'old', json.dumps(record), today()))
        self.assertTrue(all(f['rank_change']['status']=='incomparable' for f in d.summary(self.store)['items']))

    def test_watch_snapshot_freezes_selected_window_and_factor_denominator(self):
        self.save()
        before = self.digest()
        selected = d.add_watch(self.store, {'code':'990001', 'window':3})
        with self.store.db() as db:
            frozen = json.loads(db.execute('SELECT data FROM fund_discovery_selections WHERE watch_id=?', (selected['id'],)).fetchone()[0])
        self.assertEqual(frozen['window_years'], 3)
        self.assertTrue(frozen['model_version'].endswith(':3y'))
        self.assertEqual(frozen['factor_basis']['peer_codes'], ['990001', '990002', '990003'])
        self.assertEqual(frozen['method']['window_years'], 3)
        enriched = d.enrich_watches(self.store, self.store.tools.watches())[0]
        self.assertEqual(enriched['fund_discovery']['window_years'], 3)
        self.assertEqual(enriched['screening_snapshot']['window_years'], 3)
        self.assertEqual(before, self.digest())

    def test_verified_category_cannot_leak_into_requested_category(self):
        funds = [dict(f, category='fixed_plus', requested_category='short_bond') for f in self.funds]
        self.save(funds=funds)
        self.assertEqual(d.summary(self.store, 'short_bond')['items'], [])
        self.assertEqual(d.summary(self.store, 'short_bond')['unranked'], [])
        self.assertEqual(len(d.summary(self.store, 'fixed_plus')['items']), 3)

    def test_snapshot_date_matches_selected_fund_and_not_other_category(self):
        older = copy.deepcopy(self.funds)
        cut = (date.fromisoformat(today())-timedelta(days=3)).isoformat()
        for f in older:
            f['nav_history'] = [p for p in f['nav_history'] if p['date'] <= cut]
        self.save(funds=older+[fund('990010', '其他池更新资料A', 'fixed_plus')])
        result = d.add_watch(self.store, {'code':'990001','window':3})
        with self.store.db() as db:
            frozen = json.loads(db.execute('SELECT data FROM fund_discovery_selections WHERE watch_id=?', (result['id'],)).fetchone()[0])
        self.assertEqual(frozen['as_of'], frozen['metrics']['as_of'])
        self.assertEqual(frozen['as_of'], frozen['factor_basis']['end'])

    def test_source_failure_preserves_context_and_read_time_staleness(self):
        old = (date.fromisoformat(today())-timedelta(days=8)).isoformat()
        d._state(self.store, market_context=dict(reference=dict(as_of=old,available=True),
                       valuations=[dict(code='000300', as_of=old,value=12,stale=False)],
                       sources=[dict(id='csi_000300', as_of=old, status='available')]))
        result = d.summary(self.store)
        self.assertNotIn('reference', result['market_context'])
        self.assertTrue(result['market_context']['valuations'][0]['stale'])
        self.assertEqual(result['market_context']['valuations'][0]['value'], 12)
        self.assertEqual(result['market_context']['sources'][0]['status'], 'stale')
        self.assertEqual(next(s for s in result['sources'] if s.get('id')=='csi_000300')['status'], 'stale')

    def test_legacy_external_scores_are_not_returned_or_reused(self):
        self.save()
        before = d.summary(self.store)
        d._state(self.store, market_context=dict(reference=dict(score=99.9, available=True),
            sources=[dict(id='banma_reference',name='external',status='available')],
            valuations=[], source_version='public-market-v2'))
        after = d.summary(self.store)
        self.assertNotIn('reference', after['market_context'])
        self.assertEqual(after['items'], before['items'])
        self.assertTrue(after['needs_refresh'])
        self.assertNotIn('banma_reference', [s.get('id') for s in after['sources']])
        self.assertNotIn('banma_reference', [s.get('id') for s in after['market_context']['sources']])

    def test_watch_dedup_snapshot_and_no_asset_changes(self):
        self.save()
        before = self.digest()
        first = d.add_watch(self.store, {'code': '990001'})
        second = d.add_watch(self.store, {'code': '990001'})
        self.assertEqual(first['id'], second['id'])
        self.assertTrue(second['already_exists'])
        self.assertEqual(before, self.digest())
        watches = d.enrich_watches(self.store, self.store.tools.watches())
        self.assertEqual(watches[0]['screening_snapshot']['code'], '990001')
        self.assertEqual(watches[0]['fund_discovery']['peer_count'], 3)
        self.assertIsNone(watches[0]['target_price'])
        self.assertIsNone(watches[0]['target_yield'])
        with self.store.db() as db:
            db.execute('UPDATE watchlist SET active=0 WHERE id=?', (first['id'],))
        self.assertTrue(d.add_watch(self.store, {'code':'990001'})['archived'])
        self.assertEqual(self.store.tools.watches()[0]['active'], 0)

    def test_unverified_or_bad_code_cannot_become_bond_watch(self):
        self.save(funds=[{**self.funds[0], 'classification_verified':False}])
        for code in ('../../secret', '12345', '990001'):
            with self.assertRaises(ValueError):
                d.add_watch(self.store, {'code':code})

    def test_screening_snapshot_and_watch_commit_atomically(self):
        self.save()
        with self.store.db() as db:
            db.execute("CREATE TRIGGER fail_selection BEFORE INSERT ON fund_discovery_selections BEGIN SELECT RAISE(ABORT, 'snapshot unavailable'); END")
        with self.assertRaises(Exception):
            d.add_watch(self.store, {'code':'990001'})
        self.assertEqual(self.store.tools.watches(), [])

    def test_tenants_do_not_share_watch_or_private_fit(self):
        self.save()
        other = support.ScheduledStore(self.root/'other'/'a.sqlite3', seed=False)
        self.save(other)
        d.add_watch(self.store, {'code':'990001'})
        self.assertTrue(next(f for f in d.summary(self.store)['items'] if f['code']=='990001')['watched'])
        self.assertFalse(any(f['watched'] for f in d.summary(other)['items']))
        self.assertEqual(other.tools.watches(), [])

    def test_refresh_keeps_previous_values_on_failure_and_excludes_from_ranks(self):
        self.save()
        before = self.digest()
        with patch('bond_fund_data.fetch_fund', side_effect=ValueError('provider offline')):
            d.start_refresh(self.store, {'code':'990001'}, fetcher=lambda url: market_html(), background=False)
        with self.store.db() as db:
            row = db.execute('SELECT * FROM fund_discovery_cache WHERE code=?', ('990001',)).fetchone()
        self.assertEqual(json.loads(row['data'])['nav_history'], self.funds[0]['nav_history'])
        self.assertIn('provider offline', row['error'])
        self.assertEqual(len(d.summary(self.store)['items']), 0)  # Only two eligible peers remain.
        self.assertFalse(self.store.fund_discovery_running)
        self.assertEqual(before, self.digest())

    def test_single_refresh_uses_verified_data_and_locks(self):
        with patch('bond_fund_data.fetch_fund', return_value=self.funds[0]) as fetch:
            d.start_refresh(self.store, {'code':'990001'}, fetcher=lambda url: market_html(), background=False)
        fetch.assert_called_once()
        self.assertEqual(d.summary(self.store)['coverage']['shares'], 1)
        self.assertTrue(self.store.fund_discovery_lock.acquire(blocking=False))
        try:
            self.assertTrue(d.start_refresh(self.store, {'code':'990002'})['running'])
        finally:
            self.store.fund_discovery_lock.release()

    def test_partial_history_result_preserves_prior_data(self):
        self.save()
        partial = {**self.funds[0], 'nav_history':[], 'history_error':'missing dividend source'}
        with patch('bond_fund_data.fetch_fund', return_value=partial):
            d.start_refresh(self.store, {'code':'990001'}, fetcher=lambda url: market_html(), background=False)
        with self.store.db() as db:
            cached = db.execute('SELECT * FROM fund_discovery_cache WHERE code=?', ('990001',)).fetchone()
        self.assertEqual(json.loads(cached['data'])['nav_history'], self.funds[0]['nav_history'])
        self.assertIn('missing dividend source', cached['error'])

    def test_ex_date_nav_source_gap_is_reported_separately(self):
        self.save()
        missing = {**self.funds[0], 'history_issues': ['2026-07-07 除息日缺少可核验净值']}
        with patch('bond_fund_data.fetch_fund', return_value=missing):
            d.start_refresh(self.store, {'code': '990001'}, fetcher=lambda url: market_html(), background=False)
        self.assertEqual(d.summary(self.store)['data_quality'],
                         {'missing_ex_date_nav': 1, 'other_refresh_errors': 0})
        with self.store.db() as db:
            saved = db.execute("SELECT data FROM fund_discovery_cache WHERE code='990001'").fetchone()['data']
        self.assertEqual(json.loads(saved)['nav_history'], self.funds[0]['nav_history'])

    def test_invalid_input_does_not_request_external_urls(self):
        for data in ({'code':'000001&x=1'}, {'category':'equity'}, {'code':123456}):
            with self.assertRaises(ValueError):
                d.start_refresh(self.store, data, fetcher=lambda url: self.fail('external call'), background=False)

    def test_schedule_respects_enabled_auto_sync_and_persisted_slot(self):
        from connectors import TZ
        at = datetime(2026, 11, 7, 22, 35, tzinfo=TZ)
        d._state(self.store, enabled=False)
        self.assertFalse(d.due(self.store, at))
        d._state(self.store, enabled=True)
        with patch.object(d, 'start_refresh') as start:
            self.assertTrue(d.due(self.store, at))
            self.assertFalse(d.due(self.store, at))
            start.assert_called_once()
        with self.store.db() as db:
            self.store.put_setting(db, 'auto_sync', False)
        self.assertFalse(d.due(self.store, at+timedelta(days=1)))


if __name__ == '__main__':
    unittest.main()
