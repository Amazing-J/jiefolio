"""Independent synthetic ledgers for the dividend stock discovery workflow."""
import copy
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, today
from connectors import TZ
import dividend_discovery as d
from tests.test_dividend_stock_scoring import fixture


def stock(symbol='AAA', cash=4):
    value = fixture(symbol, end=date.fromisoformat(today()), annual_cash=cash)
    value.update(display_name=symbol+'股息样例', source_url='https://example.invalid/'+symbol,
                 quote=dict(price=100, date=today(), currency='USD', source='synthetic'))
    return value


class DividendDiscoveryTests(unittest.TestCase):
    def setUp(self):
        from tests import support
        import dividend_discovery
        self.enterContext(patch.object(dividend_discovery,'DEFAULT_CANDIDATES',(
            ('600036.SS','CNY','Fixture','TEST','CN'),)))
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = support.ScheduledStore(self.root/'test.sqlite3', seed=False)
        self.rows = [stock('AAA', 4), stock('BBB', 3), stock('CCC', 5)]

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, store=None, rows=None):
        store = store or self.store
        with store.db() as db:
            for value in self.rows if rows is None else rows:
                db.execute('INSERT OR REPLACE INTO dividend_discovery_cache VALUES(?,?,?,?,?)',
                    (value['symbol'], value['currency'], json.dumps(value), today(), ''))

    def digest(self):
        with self.store.db() as db:
            return {t: [tuple(r) for r in db.execute('SELECT * FROM '+t)]
                    for t in ('accounts','positions','ledger','snapshots','monthly_archives','settings')}

    def watch(self, symbol='AAA', currency='USD', **values):
        return self.store.tools.save_watch(dict(name=values.pop('name', '自选'+symbol), symbol=symbol,
            currency=currency, provider=values.pop('provider', 'yahoo'), asset_class='equity',
            strategy=values.pop('strategy', 'direct'), investment_style='dividend', region='US', **values))

    def profile(self, bound_symbol='AAA', bound_currency='USD', error='', **values):
        value = {**dict(symbol=bound_symbol, currency=bound_currency, price=85, quote_date=today(), source='self-watch-fixture',
                       ttm_dividend=4, ttm_as_of=today(), history_complete=True), **values}
        with self.store.db() as db:
            db.execute('INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)',
                       ('yahoo', bound_symbol, bound_currency, json.dumps(value), today(), error))

    @staticmethod
    def find(result, symbol):
        return next(row for row in result['items']+result['unranked']+result['excluded'] if row['symbol']==symbol)

    def test_a_share_is_default_and_watch_fields_are_available_before_research(self):
        ident = self.watch('600036.SS', 'CNY', target_prices=[{'price':30,'confirmed':True},{'price':35,'confirmed':False}],
                           target_yield=4, note='分档观察')
        before = self.digest()
        result = d.summary(self.store)
        self.assertEqual(result['market'],'CNY')
        self.assertEqual(list(result['markets']),['CNY','HKD','USD'])
        row = self.find(result,'600036.SS')
        self.assertEqual(row['watch']['id'],ident)
        self.assertEqual(row['target_prices'],[{'price':30,'confirmed':True},{'price':35,'confirmed':False}])
        self.assertEqual(row['note'],'分档观察')
        self.assertEqual(row['target_status']['confirmed_target_price'],30)
        self.assertFalse(row['target_status']['quote_available'])
        self.assertEqual(row['target_status']['condition'],'unknown')
        self.assertIsNone(row['score'])
        self.assertEqual(before,self.digest())

    def test_yahoo_index_watch_and_etf_are_included_but_not_given_company_scores(self):
        self.watch('VOO', strategy='index', name='标普500 ETF')
        self.watch('MSFT', strategy='index', name='微软观察')
        self.watch('110011', 'CNY', provider='fund_nav', strategy='index', name='场外基金')
        self.assertIn(('VOO','USD'),d.candidates(self.store))
        self.assertIn(('MSFT','USD'),d.candidates(self.store))
        self.assertNotIn(('110011.SZ','CNY'),d.candidates(self.store))
        before = d.summary(self.store,'USD')
        self.assertFalse(self.find(before,'VOO')['can_analyze'])
        self.assertIsNone(self.find(before,'VOO')['score'])
        value = stock('VOO');value['security_type']='ETF'
        self.save(rows=[value])
        row = self.find(d.summary(self.store,'USD'),'VOO')
        self.assertIsNone(row['score'])
        self.assertEqual(row['eligibility']['status'],'excluded')
        self.assertTrue(row['watched'])

    def test_target_comparison_distinguishes_price_and_combined_yield_conditions(self):
        self.watch(target_prices=[{'price':100,'confirmed':True},{'price':90,'confirmed':True},{'price':120,'confirmed':False}], target_yield=5)
        self.profile()
        self.save()
        before = self.digest()
        row = self.find(d.summary(self.store,'USD'),'AAA')
        status = row['target_status']
        self.assertEqual(status['confirmed_target_price'],100)
        self.assertAlmostEqual(status['price_distance'],-.15)
        self.assertEqual(status['entry_price'],80)
        self.assertAlmostEqual(status['entry_distance'],.0625)
        self.assertEqual(status['condition'],'waiting')
        self.assertEqual(row['quote']['price'],85)
        self.assertEqual(row['metrics']['price'],100)
        self.assertEqual(row['watch']['target_price'],100)
        self.assertEqual(len(row['watch']['target_prices']),3)
        self.assertIn('未确认目标价',status['notes'][0])
        self.assertEqual(before,self.digest())

    def test_target_edits_and_new_quotes_never_change_independent_scores_or_metrics(self):
        self.save()
        before = self.find(d.summary(self.store,'USD'),'AAA')
        ident = self.watch(target_prices=[{'price':100,'confirmed':True}])
        self.profile()
        own = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertEqual(own['score'],before['score'])
        self.assertEqual(own['rank'],before['rank'])
        self.assertEqual(own['metrics'],before['metrics'])
        self.assertEqual(own['factor_basis'],before['factor_basis'])
        self.assertEqual(own['target_status']['condition'],'reached')
        with self.store.db() as db:
            db.execute('UPDATE watchlist SET target_price=?,target_prices=? WHERE id=?',
                       (50,json.dumps([dict(price=50,confirmed=True)]),ident))
        edited = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertEqual(edited['score'],before['score'])
        self.assertEqual(edited['metrics'],before['metrics'])
        self.assertEqual(edited['target_status']['condition'],'waiting')

    def test_bad_quote_currency_future_nonfinite_error_and_adjustment_do_not_trigger_targets(self):
        self.watch(target_prices=[{'price':100,'confirmed':True}])
        value = stock('AAA');value['quote']={}
        self.save(rows=[value])
        cases=[dict(currency='CNY'),dict(quote_date='2999-01-01'),dict(price=float('inf')),
               dict(quote_date='2000-01-01'),dict(quote_date='not-a-date'),dict(price_basis='前复权价格')]
        for changes in cases:
            with self.subTest(changes=changes):
                self.profile(**changes)
                row = self.find(d.summary(self.store,'USD'),'AAA')
                self.assertFalse(row['target_status']['quote_available'])
                self.assertIsNone(row['target_status']['price_distance'])
                self.assertEqual(row['target_status']['condition'],'unknown')
                self.assertEqual(row['watch']['condition'],'unknown')
                if 'currency' in changes or 'price_basis' in changes:
                    self.assertIsNone(row['target_status']['quote_price'])
        self.profile(error='更新失败')
        self.assertEqual(self.find(d.summary(self.store,'USD'),'AAA')['condition'],'unknown')

    def test_target_yield_does_not_reuse_ranking_cash_when_self_profile_history_is_missing(self):
        self.watch(target_prices=[{'price':100,'confirmed':True}],target_yield=5)
        self.profile(history_complete=False)
        self.save()
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertTrue(row['target_status']['quote_available'])
        self.assertAlmostEqual(row['target_status']['price_distance'],-.15)
        self.assertEqual(row['target_status']['condition'],'unknown')
        self.assertIsNone(row['watch']['ttm_yield'])
        self.assertIsNotNone(row['metrics']['cash_yield_ttm'])

    def test_archived_watch_is_preserved_without_reactivation_or_target_alert(self):
        ident = self.watch(target_prices=[{'price':100,'confirmed':True}])
        self.profile()
        with self.store.db() as db:db.execute('UPDATE watchlist SET active=0 WHERE id=?',(ident,))
        self.assertNotIn(('AAA','USD'),d.candidates(self.store))
        before = self.digest()
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertTrue(row['archived'])
        self.assertEqual(row['target_status']['condition'],'archived')
        self.assertFalse(row['can_analyze'])
        self.assertEqual(row['watch']['active'],0)
        self.assertEqual(before,self.digest())

    def test_nonrepresentative_listing_keeps_its_own_targets_and_no_second_rank(self):
        rows = [stock('AAA'),stock('AAZ'),stock('BBB'),stock('CCC')]
        rows[0]['issuer_id']=rows[1]['issuer_id']='same-company'
        self.save(rows=rows)
        self.watch('AAZ',target_prices=[{'price':40,'confirmed':True}])
        self.profile('AAZ')
        result = d.summary(self.store,'USD')
        rep = self.find(result,'AAA');sibling=self.find(result,'AAZ')
        self.assertEqual(rep['target_prices'],[])
        self.assertEqual(sibling['target_price'],40)
        self.assertIsNone(sibling['score'])
        self.assertIsNone(sibling['rank'])
        self.assertEqual(sibling['representative_symbol'],'AAA')
        self.assertEqual(sibling['quote']['price'],85)
        self.assertEqual(result['coverage']['ranked'],3)

    def test_quote_refresh_preserves_separate_valuation_date_and_rejects_unverified_new_pe(self):
        self.save()
        self.watch(target_prices=[{'price':100,'confirmed':True}])
        self.profile(pe_ttm=10)
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertIsNone(row['quote'].get('pe_ttm'))
        self.assertIsNone(row['quote'].get('valuation_as_of'))
        self.profile(pe_ttm=10,valuation_as_of='2026-10-31',valuation_source='independent-valuation')
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertEqual(row['quote']['pe_ttm'],10)
        self.assertEqual(row['quote']['valuation_as_of'],'2026-10-31')

    def test_failed_public_cache_quote_does_not_trigger_target_without_independent_valid_quote(self):
        self.save()
        self.watch(target_prices=[{'price':120,'confirmed':True}])
        with self.store.db() as db:
            db.execute("UPDATE dividend_discovery_cache SET error='source unavailable' WHERE symbol='AAA'")
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertFalse(row['target_status']['quote_available'])
        self.assertEqual(row['condition'],'unknown')
        self.profile()
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertTrue(row['target_status']['quote_available'])
        self.assertEqual(row['condition'],'reached')
        self.assertIsNone(row['score'])

    def test_target_fields_and_watch_cache_are_not_mutated_by_reads(self):
        self.save()
        self.watch(target_prices=[{'price':100,'confirmed':False}],target_yield=5,note='观察理由')
        self.profile()
        def personal():
            with self.store.db() as db:
                return {table:[tuple(r) for r in db.execute('SELECT * FROM '+table)]
                        for table in ('watchlist','market_profiles','dividend_discovery_cache','dividend_discovery_selections')}
        before = personal()
        d.summary(self.store,'USD');d.summary(self.store,'CNY')
        self.assertEqual(before,personal())

    def test_same_issuer_across_a_and_h_markets_keeps_targets_in_own_currency(self):
        self.watch('601398.SS','CNY',target_prices=[{'price':5,'confirmed':True}],note='A股目标')
        self.watch('1398.HK','HKD',target_prices=[{'price':6,'confirmed':True}],note='港股目标')
        a = self.find(d.summary(self.store,'CNY'),'601398.SS')
        h = self.find(d.summary(self.store,'HKD'),'1398.HK')
        self.assertEqual(a['target_price'],5)
        self.assertEqual(a['watch']['currency'],'CNY')
        self.assertEqual(a['note'],'A股目标')
        self.assertEqual(h['target_price'],6)
        self.assertEqual(h['watch']['currency'],'HKD')
        self.assertEqual(h['note'],'港股目标')

    def test_canonical_watch_and_profile_codes_join_one_row(self):
        ident = self.watch('SH.600036','CNY',target_prices=[{'price':50,'confirmed':True}])
        self.profile('600036.SS',bound_currency='CNY',symbol='SH.600036',price=40)
        result = d.summary(self.store,'CNY')
        rows = [row for row in result['items']+result['unranked']+result['excluded'] if row['symbol']=='600036.SS']
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]['watch']['id'],ident)
        self.assertTrue(rows[0]['target_status']['quote_available'])
        self.assertAlmostEqual(rows[0]['target_status']['price_distance'],-.2)

    def test_active_canonical_watch_wins_over_legacy_archived_alias(self):
        active = self.watch('600036.SS','CNY',target_prices=[{'price':40,'confirmed':True}])
        archived = self.watch('600900.SS','CNY',target_prices=[{'price':99,'confirmed':True}])
        with self.store.db() as db:
            db.execute("UPDATE watchlist SET symbol='600036.SH',active=0 WHERE id=?",(archived,))
        row = self.find(d.summary(self.store,'CNY'),'600036.SS')
        self.assertEqual(row['watch_id'],active)
        self.assertEqual(row['target_price'],40)
        self.assertFalse(row['archived'])

    def test_quote_source_is_the_price_source_and_mixed_cash_source_does_not_trigger_yield(self):
        self.save()
        self.watch(target_prices=[{'price':100,'confirmed':True}],target_yield=5)
        self.profile(source='Yahoo Finance 历史派息',quote_source='富途 OpenAPI 行情')
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertEqual(row['target_status']['quote_source'],'富途 OpenAPI 行情')
        self.assertEqual(row['quote']['source'],'富途 OpenAPI 行情')
        self.assertTrue(row['target_status']['quote_available'])
        self.assertAlmostEqual(row['target_status']['price_distance'],-.15)
        self.assertEqual(row['target_status']['condition'],'unknown')
        self.assertIsNone(row['target_status']['ttm_source'])
        self.profile(source='富途 OpenAPI · 税前TTM',quote_source='富途 OpenAPI · 行情')
        row = self.find(d.summary(self.store,'USD'),'AAA')
        self.assertEqual(row['target_status']['entry_price'],80)
        self.assertEqual(row['target_status']['condition'],'waiting')
        self.assertEqual(row['target_status']['ttm_source'],'富途 OpenAPI · 税前TTM')

    def test_sdk_adjustment_tokens_cannot_supply_a_target_quote(self):
        watch=dict(active=True,target_prices=[dict(price=100,confirmed=True)],
                   profile=dict(price=85,currency='USD',quote_date=today(),source='SDK quote fixture'))
        for basis in ('QFQ','HFQ','AuType.QFQ','AuType_HFQ'):
            with self.subTest(basis=basis):
                value=dict(symbol='AAA',currency='USD',quote={})
                candidate=copy.deepcopy(watch)
                candidate['profile']['price_basis']=basis
                d._watch_context(value,candidate)
                self.assertFalse(value['target_status']['quote_available'])
                self.assertIsNone(value['target_status']['quote_price'])
                self.assertEqual(value['target_status']['condition'],'unknown')
        for basis in ('AuType.NONE','unadjusted','未复权原始收盘价'):
            with self.subTest(basis=basis):
                value=dict(symbol='AAA',currency='USD',quote={})
                candidate=copy.deepcopy(watch)
                candidate['profile']['price_basis']=basis
                d._watch_context(value,candidate)
                self.assertTrue(value['target_status']['quote_available'])
                self.assertEqual(value['target_status']['condition'],'reached')

    def test_summary_is_read_only_separates_markets_and_omits_big_arrays(self):
        self.save()
        before = self.digest()
        result = d.summary(self.store, 'USD')
        self.assertEqual(result['coverage']['ranked'], 3)
        self.assertEqual(result['coverage']['scored'], 3)
        self.assertEqual(result['model_version'], 'dividend-history-v1')
        self.assertEqual(result['as_of'], result['items'][0]['metrics']['as_of'])
        self.assertTrue(all(r['currency']=='USD' for r in result['items']))
        self.assertTrue(all('history' not in r and 'dividends' not in r for r in result['items']))
        self.assertEqual(d.summary(self.store, 'HKD')['items'], [])
        self.assertEqual(before, self.digest())
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dividend_discovery_runs').fetchone()[0], 0)

    def test_single_stock_keeps_absolute_score_but_not_a_rank(self):
        self.save(rows=self.rows[:1])
        result = d.summary(self.store, 'USD')
        self.assertEqual(result['coverage']['scored'], 1)
        self.assertEqual(result['coverage']['ranked'], 0)
        self.assertIsNone(result['items'][0]['rank'])
        d._freeze(self.store)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dividend_discovery_runs').fetchone()[0], 0)

    def test_watch_snapshot_dedup_archive_and_asset_isolation(self):
        self.save()
        before = self.digest()
        result = d.add_watch(self.store, {'symbol':'AAA', 'currency':'USD'})
        again = d.add_watch(self.store, {'symbol':'AAA', 'currency':'USD'})
        self.assertEqual(result['id'], again['id'])
        self.assertTrue(again['already_exists'])
        watches = d.enrich_watches(self.store, self.store.tools.watches())
        snapshot = watches[0]['dividend_screening_snapshot']
        self.assertEqual(snapshot['model_version'], 'dividend-history-v1')
        self.assertEqual(snapshot['selected_symbol'], 'AAA')
        self.assertEqual(snapshot['metrics']['as_of'], snapshot['factor_basis']['end'])
        self.assertEqual(watches[0]['investment_style'], 'dividend')
        self.assertIsNone(watches[0]['target_price'])
        self.assertIsNone(watches[0]['target_yield'])
        self.assertEqual(before, self.digest())
        row = next(r for r in d.summary(self.store, 'USD')['items'] if r['symbol']=='AAA')
        self.assertTrue(row['watched'])
        self.assertTrue(row['can_analyze'])
        with self.store.db() as db:
            db.execute('UPDATE watchlist SET active=0 WHERE id=?', (result['id'],))
        self.assertTrue(d.add_watch(self.store, {'symbol':'AAA','currency':'USD'})['archived'])
        row = next(r for r in d.summary(self.store, 'USD')['items'] if r['symbol']=='AAA')
        self.assertTrue(row['can_analyze'])

    def test_public_candidate_analysis_entry_does_not_require_a_watch(self):
        self.save();before=self.digest()
        row=self.find(d.summary(self.store,'USD'),'AAA')
        self.assertTrue(row['can_analyze']);self.assertFalse(row['watched']);self.assertFalse(row['held'])
        pending=self.find(d.summary(self.store,'CNY'),'600036.SS')
        self.assertTrue(pending['can_analyze'])
        with self.store.db() as db:
            db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',
                ('AAA','USD',json.dumps(dict(symbol='AAA',currency='USD',security_type='ETF')),today(),''))
        self.assertFalse(self.find(d.summary(self.store,'USD'),'AAA')['can_analyze'])
        self.assertEqual(before,self.digest())

    def test_watch_snapshot_and_watch_commit_are_atomic(self):
        self.save()
        with self.store.db() as db:
            db.execute("CREATE TRIGGER fail_dividend_selection BEFORE INSERT ON dividend_discovery_selections BEGIN SELECT RAISE(ABORT,'blocked'); END")
        with self.assertRaises(Exception):
            d.add_watch(self.store, {'symbol':'AAA','currency':'USD'})
        self.assertEqual(self.store.tools.watches(), [])

    def test_refresh_preserves_seed_issuer_and_freezes_without_touching_assets(self):
        value = stock('AAA')
        value['issuer_id'] = None
        before = self.digest()
        with patch.object(d, 'candidates', return_value={('AAA','USD'):dict(symbol='AAA',currency='USD',name='甲公司',issuer_id='parent',region='US')}), \
             patch('dividend_stock_data.fetch_stock', return_value=value):
            d.start_refresh(self.store, {'market':'USD'}, fetcher=lambda _: {}, background=False)
        self.assertEqual(d._load(self.store)[1][0]['issuer_id'], 'parent')
        self.assertFalse(self.store.dividend_discovery_running)
        self.assertEqual(before, self.digest())
        self.save()
        d._freeze(self.store)
        d._freeze(self.store)
        with self.store.db() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dividend_discovery_runs').fetchone()[0], 1)

    def test_failed_refresh_retains_dates_and_exits_ranking(self):
        self.save()
        before = self.digest()
        with patch('dividend_stock_data.fetch_stock', side_effect=ValueError('source offline')):
            d.start_refresh(self.store, {'symbol':'AAA','currency':'USD'}, fetcher=lambda _: {}, background=False)
        row = next(r for r in d.summary(self.store, 'USD')['unranked'] if r['symbol']=='AAA')
        self.assertIsNone(row['score'])
        self.assertEqual(row['metrics']['as_of'], self.rows[0]['history'][-1]['date'])
        self.assertEqual(before, self.digest())
        self.assertTrue(self.store.dividend_discovery_lock.acquire(blocking=False))
        self.store.dividend_discovery_lock.release()

    def test_cash_parse_failure_retains_verified_history_instead_of_erasing_events(self):
        self.save()
        bad = copy.deepcopy(self.rows[0])
        bad.update(dividends=[], errors=['现金事件金额缺失'])
        bad['dividend_coverage']['complete'] = False
        with patch('dividend_stock_data.fetch_stock', return_value=bad):
            d.start_refresh(self.store, {'symbol':'AAA','currency':'USD'}, fetcher=lambda _: {}, background=False)
        cached = next(r for r in d._load(self.store)[1] if r['symbol']=='AAA')
        self.assertEqual(cached['dividends'], self.rows[0]['dividends'])
        self.assertTrue(cached['dividend_coverage']['complete'])
        self.assertIn('保留原图表',cached['_error'])
        self.assertIsNone(next(r for r in d.summary(self.store,'USD')['unranked'] if r['symbol']=='AAA')['score'])

    def test_single_code_refresh_does_not_initialize_unfetched_market_pool(self):
        with patch('dividend_stock_data.fetch_stock', return_value=self.rows[0]):
            d.start_refresh(self.store, {'symbol':'AAA','currency':'USD'}, fetcher=lambda _: {}, background=False)
        self.assertFalse(d.summary(self.store,'USD')['initialized'])
        self.assertEqual(d.summary(self.store,'USD')['coverage']['scored'],1)

    def test_tenants_and_personal_holdings_stay_isolated(self):
        self.save()
        other = Store(self.root/'other.sqlite3', seed=False)
        self.save(other)
        with self.store.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',('USD',7,today(),'synthetic',''))
        self.store.save_position(dict(account='模拟账户',name='甲公司',symbol='AAA',currency='USD',quantity=2,
            price=100,provider='manual',asset_class='equity',strategy='direct',region='US',quote_date=today()))
        d.add_watch(self.store, {'symbol':'AAA','currency':'USD'})
        own = next(r for r in d.summary(self.store,'USD')['items'] if r['symbol']=='AAA')
        remote = next(r for r in d.summary(other,'USD')['items'] if r['symbol']=='AAA')
        self.assertTrue(own['held'])
        self.assertTrue(own['watched'])
        self.assertFalse(remote['held'])
        self.assertFalse(remote['watched'])
        self.assertEqual(other.tools.watches(), [])

    def test_bad_identity_etf_and_unfetched_watch_never_mutate(self):
        before = self.digest()
        for payload in ({'symbol':'../secret','currency':'USD'},{'symbol':'0941.HK','currency':'USD'},
                        {'symbol':'AAA','currency':'BAD'},{'market':'UK'}):
            with self.assertRaises(ValueError):
                d.start_refresh(self.store,payload,fetcher=lambda _: self.fail('unexpected network'),background=False)
        with self.assertRaises(ValueError):
            d.add_watch(self.store, {'symbol':'AAA','currency':'USD'})
        self.save(rows=[{**self.rows[0], 'security_type':'ETF'}])
        with self.assertRaises(ValueError):
            d.add_watch(self.store, {'symbol':'AAA','currency':'USD'})
        self.assertEqual(before,self.digest())

    def test_schedule_respects_enabled_auto_sync_and_slot(self):
        at = datetime(2026,11,9,22,35,tzinfo=TZ)
        d._state(self.store,enabled=False)
        self.assertFalse(d.due(self.store,at))
        d._state(self.store,enabled=True)
        with patch.object(d,'start_refresh') as run:
            self.assertTrue(d.due(self.store,at))
            self.assertFalse(d.due(self.store,at))
            run.assert_called_once()
        with self.store.db() as db:
            self.store.put_setting(db,'auto_sync',False)
        self.assertFalse(d.due(self.store,at+timedelta(days=1)))

    def test_new_public_source_generation_refreshes_enabled_tenant_once(self):
        at = datetime(2026,11,9,8,0,tzinfo=TZ)
        with patch.object(d, '_public_generation', return_value='public-generation-2'), patch.object(d, 'start_refresh') as run:
            self.assertFalse(d.due(self.store,at))
            d._state(self.store,enabled=True,public_cache_generation='public-generation-1')
            self.assertTrue(d.due(self.store,at))
            self.assertFalse(d.due(self.store,at))
            run.assert_called_once()
            self.assertEqual(d._load(self.store)[0]['public_cache_generation'],'public-generation-2')
        with self.store.db() as db:
            self.store.put_setting(db,'auto_sync',False)
        with patch.object(d, '_public_generation', return_value='public-generation-3'), patch.object(d, 'start_refresh') as run:
            self.assertFalse(d.due(self.store,at))
            run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
