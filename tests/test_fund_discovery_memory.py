from tests import support
"""Offline fund refresh checks with small synthetic histories and no provider I/O."""
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import weakref

from app import Store, TZ
import bond_fund_scoring
import fund_discovery as discovery
from tests.test_bond_fund_scoring import fixture


DAY = date(2026, 12, 27)


def sample(i, category='short_bond', name=None):
    return dict(code=f'{i:06d}', category=category, name=name or f'合成{i}A', currency='CNY',
                classification_verified=True, nav_history=[dict(date='2026-12-25', nav=1.001, cash_dividend=0)])


class FundRefreshMemoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'synthetic.sqlite3'
        self.store = support.ScheduledStore(self.path, seed=False)
        for target, value in [('fund_discovery.today', lambda: DAY.isoformat()),
                              ('bond_fund_data.fetch_text', lambda _: ''),
                              ('market_sources.refresh', lambda *a, **kw: {}),
                              ('fund_risk.public_profiles', lambda: {})]:
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def seed(self, rows):
        with self.store.db() as db:
            for row in rows:
                db.execute('INSERT INTO fund_discovery_cache VALUES(?,?,?,?)',
                           (row['code'], json.dumps(row), 'original', ''))

    def run_refresh(self, catalog, fetch):
        with patch('bond_fund_data.discover', lambda _: catalog), patch('bond_fund_data.fetch_fund', fetch):
            discovery.start_refresh(self.store, background=False)
        self.assertFalse(self.store.fund_discovery_running)
        self.assertFalse(self.store.fund_discovery_lock.locked())
        return discovery._read_state(self.store)

    def test_314_historical_shares_keep_four_in_flight_and_release_before_freeze(self):
        # Long-history performance measurements run separately. Keep this many-
        # share fixture lightweight while testing the actual database and pool.
        def share(i):
            return sample(i, name='同组A' if i == 313 else '同组C')

        self.seed(share(i) for i in range(314))
        seen, observed, progress, retained = [], [], [], []
        live = weakref.WeakSet()
        barrier = threading.Barrier(4, timeout=5)
        real_state = discovery._state
        real_freeze = discovery._freeze_runs

        def freeze(store):
            retained.append(len(live))
            real_freeze(store)

        def record(store, **values):
            real_state(store, **values)
            if values.get('progress', {}).get('total') == 314:
                progress.append(values['progress']['processed'])

        class Tracked(ThreadPoolExecutor):
            def submit(self, fn, code, *args, **kwargs):
                seen.append(code)
                observed.append(len(seen) - progress[-1])
                future = super().submit(fn, code, *args, **kwargs)
                live.add(future)
                return future

        def fetch(code, *args, **kwargs):
            if int(code) < 4:
                barrier.wait()
            return share(int(code))

        with patch.object(discovery, 'ThreadPoolExecutor', Tracked), patch.object(discovery, '_state', record), \
             patch.object(discovery, '_freeze_runs', freeze):
            result = self.run_refresh([share(0)], fetch)
        self.assertEqual(result['error'], '')
        self.assertEqual(seen, [f'{i:06d}' for i in range(314)])
        self.assertEqual(max(observed), 4)
        self.assertEqual(retained, [0])
        self.assertEqual(progress, list(range(315)))
        prepared = discovery._prepare(discovery._cached(self.store))
        self.assertEqual([f['code'] for f in prepared], ['000313'])
        self.assertEqual([s['code'] for s in prepared[0]['share_classes']], [seen[-1], *seen[:-1]])

    def test_cancelled_failed_and_partial_results_keep_exact_old_rows_and_do_not_accumulate(self):
        rows = [sample(i) for i in range(20)]
        self.seed(rows)
        refs = weakref.WeakSet()
        live = []

        class Immediate(ThreadPoolExecutor):
            def submit(self, fn, code, *args, **kwargs):
                f = Future()
                i = int(code)
                if i % 4 == 0:
                    f.cancel()
                elif i % 4 == 1:
                    f.set_exception(OSError('synthetic offline'))
                elif i % 4 == 2:
                    f.set_result(dict(sample(i), nav_history=[], history_error='partial'))
                else:
                    f.set_result(dict(sample(i), marker='new'))
                refs.add(f)
                live.append(len(refs))
                return f

        with patch.object(discovery, 'ThreadPoolExecutor', Immediate):
            result = self.run_refresh([], lambda *a, **kw: self.fail('executor simulates all responses'))
        self.assertEqual(result['progress'], {'processed': 20, 'total': 20})
        self.assertEqual(len(result['error'].split('；')), 5)
        self.assertLessEqual(max(live), 4)
        self.assertFalse(refs)
        with self.store.db() as db:
            saved = db.execute('SELECT data,error FROM fund_discovery_cache ORDER BY code').fetchall()
        for i, (data, error) in enumerate(saved):
            if i % 4 == 3:
                self.assertEqual(json.loads(data)['marker'], 'new')
                self.assertFalse(error)
            else:
                self.assertEqual(data, json.dumps(rows[i]))
                self.assertIn(('取消', 'synthetic offline', 'partial')[i % 4], error)

    def test_abort_during_progress_cancels_pending_work_and_unlocks(self):
        jobs = []
        real_state = discovery._state

        class Paused(ThreadPoolExecutor):
            def submit(self, fn, code, *args, **kwargs):
                future = Future()
                if len(jobs) < 298:
                    future.set_result(sample(int(code)))
                jobs.append(future)
                return future

        def abort(store, **values):
            if values.get('progress', {}).get('processed') == 298:
                raise OSError('progress unavailable')
            real_state(store, **values)

        with patch.object(discovery, 'ThreadPoolExecutor', Paused), patch.object(discovery, '_state', abort), \
             patch.object(discovery, '_freeze_runs') as freeze:
            state = self.run_refresh([sample(i, name='同组C') for i in range(314)], None)
        self.assertIn('progress unavailable', state['error'])
        self.assertEqual(len(jobs), 301)
        self.assertTrue(all(f.cancelled() for f in jobs[298:]))
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM fund_discovery_cache').fetchone()[0], 298)
        freeze.assert_not_called()

    def test_history_is_decoded_once_per_read_and_cached_risk_stays_separate(self):
        row = sample(21)
        row['risk_profile'] = dict(code=row['code'], status='available', as_of='2026-09-30',
                                   checked_at='2026-12-10T00:00:00+08:00')
        self.seed([row])
        loaded = []
        risks = []
        decode = json.loads

        def observe(raw, *args, **kwargs):
            value = decode(raw, *args, **kwargs)
            if isinstance(value, dict) and 'nav_history' in value:
                loaded.append(value['code'])
            return value

        def fetch(code, fetcher, risk_profile):
            risks.append(risk_profile)
            return dict(sample(21), risk_profile=dict(code=code, status='unavailable', reason='synthetic'))

        with patch.object(json, 'loads', observe):
            state = self.run_refresh([], fetch)
        self.assertEqual(state['error'], '')
        # Pool selection, old-history validation and freezing, once each.
        self.assertEqual(loaded, [row['code']] * 3)
        self.assertEqual(risks, [row['risk_profile']])
        saved = discovery._cached(self.store)[0]
        self.assertEqual(saved['risk_profile']['as_of'], row['risk_profile']['as_of'])
        self.assertEqual(saved['risk_profile']['last_error'], 'synthetic')

    def test_failed_batch_and_restart_keep_one_daily_claim(self):
        start = datetime(2026, 12, 27, 9, 0, 31, tzinfo=TZ)

        class Clock(datetime):
            current = start

            @classmethod
            def now(cls, tz=None):
                return cls.current.astimezone(tz)

        workers = []
        thread = threading.Thread

        def make_thread(*args, **kwargs):
            workers.append(thread(*args, **kwargs))
            return workers[-1]

        with patch.object(discovery, 'datetime', Clock), patch('bond_fund_data.discover', side_effect=OSError('offline')) as source:
            with patch.object(threading, 'Thread', make_thread):
                self.assertTrue(discovery.due(self.store, start))
                workers[-1].join(5)
                self.assertFalse(workers[-1].is_alive())
            self.assertIn('offline', discovery._read_state(self.store)['error'])
            reopened = support.ScheduledStore(self.path, seed=False)
            for minutes in (1, 28, 96, 108, 116, 600):
                self.assertFalse(discovery.due(reopened, start + timedelta(minutes=minutes)))
            Clock.current = start + timedelta(days=1)
            with patch.object(threading, 'Thread', make_thread):
                self.assertTrue(discovery.due(reopened, Clock.current))
                workers[-1].join(5)
                self.assertFalse(workers[-1].is_alive())
                self.assertFalse(reopened.fund_discovery_lock.locked())
                self.assertFalse(reopened.fund_discovery_running)
                self.assertFalse(discovery.due(support.ScheduledStore(self.path, seed=False), Clock.current + timedelta(minutes=1)))
            self.assertEqual(source.call_count, 2)

    def test_catalog_family_limit_extra_siblings_and_historical_category_filter(self):
        catalog = [sample(i) for i in range(31)] + [sample(40, name='合成0C')]
        prior = [sample(30), sample(41, 'fixed_plus'), dict(sample(42, 'unknown'), requested_category='short_bond')]
        self.seed(prior)
        with patch('bond_fund_data.discover', lambda _: list(reversed(catalog))):
            pool = discovery._refresh_inputs(self.store, 'short_bond', None, None)
        self.assertEqual(list(pool), [f'{i:06d}' for i in [*range(30), 40, 30, 42]])
        self.assertTrue(all('nav_history' not in item for item in pool.values()))
        self.assertEqual(list(discovery._refresh_inputs(self.store, None, '000041', None)), ['000041'])

    def test_grouped_freeze_matches_all_categories_and_all_years_including_fingerprints(self):
        rows = []
        for index, category in enumerate(discovery.CATEGORIES):
            for n in range(3):
                code = f'{10*index+n:06d}'
                row = fixture(code, end=DAY, years=5, category=category, growth=.00003 + n*.000011)
                rows.append(dict(row, name='合成'+code+'A'))
        rows.append(dict(rows[0], name='合成000000C', code='000099'))
        self.seed(rows)
        candidates = discovery._prepare(discovery._cached(self.store))
        expected = []
        for years in (1, 3, 5):
            ranked = bond_fund_scoring.rank_funds(candidates, as_of=DAY.isoformat(), window_years=years)
            expected.extend(discovery._run_records(ranked, years))
        self.assertEqual(len(expected), 9)
        discovery._freeze_runs(self.store)
        with self.store.db() as db:
            frozen = [json.loads(r[0]) for r in db.execute('SELECT data FROM fund_discovery_runs ORDER BY id')]
            persisted = [json.loads(r[0]) for r in db.execute('SELECT data FROM fund_discovery_cache ORDER BY rowid')]
        self.assertEqual(frozen, expected)
        self.assertEqual(persisted, rows)
