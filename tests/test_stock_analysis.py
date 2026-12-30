"""Dated research fixtures; no real accounts, network, or portfolio writes."""
from datetime import date, datetime, timedelta
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from app import Store, today
import stock_analysis as s


def research(symbol='TEST', currency='USD', end=None):
    end=date.fromisoformat(end or today())
    history=[]
    value=100
    for offset in range(760,-1,-1):
        day=end-timedelta(days=offset)
        if day.weekday()>=5:continue
        value*=1.0002
        history.append(dict(date=day.isoformat(),close=value,adjusted_close=value,raw_close=value))
    period=(end.replace(year=end.year-1,month=12,day=31)).isoformat()
    report=dict(period_end=period,period_type='annual',currency='CNY',unit='currency_units',
                capital_expenditure_convention='cash_flow_signed',revenue=120,net_income=20,operating_cash_flow=30,capital_expenditure=-10)
    return dict(symbol=symbol,currency=currency,security_type='EQUITY',history=history,history_adjustment='same-source adjusted closes',
        company=dict(name='合成公司',sector='Technology',metrics={}),financials=dict(currency='CNY',reports=[report],source='fixture',source_url='https://example.invalid/financial?period2=1'),
        events=[dict(id='NEWS1',title='合成公司新闻',symbol=symbol,date=end.isoformat(),url='https://example.invalid/article',source='fixture')],
        source='fixture',source_url='https://example.invalid/quote',errors=[])


class StockAnalysisTests(unittest.TestCase):
    def setUp(self):
        from tests import support
        import dividend_discovery
        self.enterContext(patch.object(dividend_discovery,'DEFAULT_CANDIDATES',(
            ('600036.SS','CNY','Fixture','TEST','CN'),('600900.SS','CNY','Fixture B','TEST2','CN'),)))
        self.tmp=tempfile.TemporaryDirectory()
        self.store=support.ScheduledStore(Path(self.tmp.name)/'assets.sqlite3',seed=False)
        with self.store.db() as db:
            for curr,rate in [('CNY',1),('USD',7),('HKD',.9)]:
                db.execute('INSERT INTO fx VALUES(?,?,?,?,?)',(curr,rate,today(),'fixture',''))
            self.aid=self.store.account(db,'合成账户','USD')
        self.pid=self.store.save_position(dict(account_id=self.aid,name='合成公司',symbol='TEST',quote_symbol='TEST',currency='USD',
            asset_class='equity',strategy='direct',provider='yahoo',quantity=10,price=100,cost_basis=900,quote_date=today()))
        self.fixture=research()

    def tearDown(self):self.tmp.cleanup()

    def digest(self):
        with self.store.db() as db:
            return {t:[tuple(r) for r in db.execute('SELECT * FROM '+t)] for t in
                ('accounts','positions','ledger','snapshots','monthly_archives','portfolio_baseline','settings','watchlist','market_profiles')}

    def cache(self,data=None,error=''):
        with self.store.db() as db:
            db.execute('INSERT OR REPLACE INTO stock_research_cache VALUES(?,?,?,?,?)',('TEST','USD',json.dumps(data or self.fixture),today()+'T12:00:00+08:00',error))

    def test_read_only_company_reports_use_original_currency(self):
        self.cache();before=self.digest()
        item=s.summary(self.store)['items'][0]
        self.assertTrue(item['held']);self.assertEqual(item['financials']['latest']['currency'],'CNY')
        self.assertEqual(item['currency'],'USD');self.assertIsNotNone(item['price']['return_1y'])
        review=item['financial_review'];self.assertEqual(review['currency'],'CNY')
        self.assertEqual(review['status'],'calculated')
        self.assertAlmostEqual(review['checks'][0]['value'],1/6)
        self.assertEqual(review['checks'][1]['value'],1.5)
        self.assertEqual(review['checks'][2]['value'],20)
        self.assertEqual(before,self.digest())

    def test_financial_industry_and_unknown_units_do_not_trigger_generic_cashflow_warning(self):
        f=research();f['company']['sector']='Financial Services';f['financials']['reports'][0]['operating_cash_flow']=-1
        self.cache(f);item=s.summary(self.store)['items'][0]
        self.assertFalse(any(c['type']=='cashflow' for c in item['changes']))
        self.assertEqual(item['financial_review']['checks'][1]['status'],'not_applicable')
        f=research();del f['financials']['reports'][0]['unit'];f['financials']['reports'][0]['operating_cash_flow']=-1
        self.cache(f);item=s.summary(self.store)['items'][0]
        self.assertFalse(any(c['type']=='cashflow' for c in item['changes']))
        self.assertEqual(item['financial_review']['status'],'missing')

    def test_partial_refresh_cannot_certify_legacy_units_or_capex_signs(self):
        old=dict(self.fixture['financials']['reports'][0],source='old fixture',source_url='https://example.invalid/old')
        del old['unit'];del old['capital_expenditure_convention']
        new={k:v for k,v in old.items() if k not in ('net_income','operating_cash_flow','capital_expenditure')}
        new.update(unit='currency_units',capital_expenditure_convention='cash_flow_signed',revenue=150,
                   source='new fixture',source_url='https://example.invalid/new')
        merged=s._merge_financial_report(old,new)
        self.assertIsNone(merged['unit']);self.assertIsNone(merged['capital_expenditure_convention'])
        self.assertEqual(merged['operating_cash_flow'],30)
        self.assertEqual(merged['field_evidence']['operating_cash_flow']['source_url'],'https://example.invalid/old')
        self.assertEqual(merged['field_evidence']['revenue']['source_url'],'https://example.invalid/new')
        review=s.stock_financial_review.build({'reports':[merged]},self.fixture['company'],as_of=today())
        self.assertTrue(all(c['value'] is None for c in review['checks']))
        complete=dict(self.fixture['financials']['reports'][0],source='new fixture',source_url='https://example.invalid/new')
        replaced=s._merge_financial_report(merged,complete)
        self.assertEqual(replaced['unit'],'currency_units')
        self.assertEqual(replaced['capital_expenditure_convention'],'cash_flow_signed')
        self.assertNotIn('unit_issue',replaced);self.assertNotIn('retained_fields',replaced)

    def test_preserved_capex_with_known_unit_still_needs_its_own_sign_evidence(self):
        old=dict(self.fixture['financials']['reports'][0],source='old fixture',source_url='https://example.invalid/old')
        del old['capital_expenditure_convention']
        new={**old,'capital_expenditure':None,'capital_expenditure_convention':'cash_flow_signed'}
        merged=s._merge_financial_report(old,new)
        self.assertEqual(merged['unit'],'currency_units')
        self.assertIsNone(merged['capital_expenditure_convention'])

    def test_real_research_refresh_keeps_legacy_units_unverified_until_full_replacement(self):
        legacy=research();old=legacy['financials']['reports'][0]
        old.update(source='old fixture',source_url='https://example.invalid/old')
        del old['unit'];del old['capital_expenditure_convention'];self.cache(legacy)
        fresh=research();row=fresh['financials']['reports'][0]
        for key in ('net_income','operating_cash_flow','capital_expenditure'):row.pop(key)
        row.update(revenue=150,source='new fixture',source_url='https://example.invalid/new')
        before=self.digest()
        with patch('stock_research_data.fetch_research',return_value=fresh):s.start_refresh(self.store,background=False)
        item=s.summary(self.store)['items'][0]
        self.assertIsNone(item['financials']['latest']['unit'])
        self.assertEqual(item['financials']['latest']['operating_cash_flow'],30)
        self.assertTrue(all(c['value'] is None for c in item['financial_review']['checks']))
        self.assertEqual(before,self.digest())
        full=research();full['financials']['reports'][0].update(source='full fixture',source_url='https://example.invalid/full')
        with patch('stock_research_data.fetch_research',return_value=full):s.start_refresh(self.store,background=False)
        updated=s.summary(self.store)['items'][0]
        self.assertEqual(updated['financial_review']['status'],'calculated')
        self.assertEqual(updated['history'][1]['financial_review']['status'],'missing')
        self.assertEqual(before,self.digest())

    def test_same_security_different_issuer_labels_still_counts_all_accounts(self):
        with self.store.db() as db:
            db.execute('UPDATE positions SET issuer=? WHERE id=?',('公司别名甲',self.pid))
            aid=self.store.account(db,'第二合成账户','USD')
        self.store.save_position(dict(account_id=aid,name='合成公司',symbol='TEST',currency='USD',asset_class='equity',strategy='direct',
            provider='yahoo',quantity=10,price=100,cost_basis=900,quote_date=today(),issuer='公司别名乙'))
        item=s.summary(self.store)['items'][0]
        self.assertEqual(item['portfolio']['position_count'],2)
        self.assertEqual(item['portfolio']['issuer_value_cny'],item['portfolio']['value_cny'])

    def test_daily_return_uses_adjusted_series_not_raw_split_prices(self):
        f=research();f['history'][-1]['raw_close']=f['history'][-2]['raw_close']/2
        self.cache(f);p=s.summary(self.store)['items'][0]['price']
        self.assertAlmostEqual(p['change_1d'],.0002)
        self.assertGreater(p['value'],0)

    def test_conflicting_history_and_sparse_year_do_not_show_false_zero_drawdown(self):
        f=research();f['history'].append({**f['history'][-1],'adjusted_close':1})
        self.assertEqual(s._price(f,{})['quality'],'conflict')
        f=research();f['history']=[f['history'][0],f['history'][-1]]
        self.assertIsNone(s._price(f,{})['drawdown'])

    def test_stale_and_future_profile_cannot_replace_fresh_research_price(self):
        for dt in ('2000-01-01','2999-01-01'):
            p=s._price(self.fixture,dict(price=999,quote_date=dt))
            self.assertNotEqual(p['value'],999)

    def test_wrong_currency_profile_and_valuation_ignored(self):
        self.cache()
        with self.store.db() as db:
            db.execute('INSERT INTO market_profiles VALUES(?,?,?,?,?,?)',('yahoo','TEST','USD',json.dumps(dict(price=999,currency='CNY',quote_date=today(),pe_ttm=1)),today(),''))
        item=s.summary(self.store)['items'][0]
        self.assertNotEqual(item['price']['value'],999);self.assertIsNone(item['valuation']['pe_ttm'])

    def test_personal_conditions_review_and_cashflow_flags(self):
        f=research();f['financials']['reports'][0]['operating_cash_flow']=-1;self.cache(f)
        result=s.save_thesis(self.store,dict(symbol='TEST',currency='USD',thesis='关注现金回款',review_date=today(),conditions={'max_weight_percent':5}))
        types={c['type'] for c in result['item']['changes']}
        self.assertTrue({'weight','review','cashflow'}<=types)
        self.assertEqual(result['item']['thesis']['text'],'关注现金回款')

    def test_future_unrelated_or_old_news_not_a_new_event(self):
        f=research();f['events']=[dict(id='x',date='2999-01-01',symbol='TEST'),dict(id='y',date=today(),symbol='OTHER'),dict(id='z',date='2000-01-01',symbol='TEST')]
        self.cache(f);item=s.summary(self.store)['items'][0]
        self.assertEqual(item['events'],[])
        self.assertFalse(any(c['type']=='event' for c in item['changes']))

    def test_snapshot_stable_when_only_request_query_timestamp_changes(self):
        self.cache();item=s.summary(self.store)['items'][0];s._freeze(self.store,item)
        f=research();f['financials']['source_url']='https://example.invalid/financial?period2=999';self.cache(f)
        s._freeze(self.store,s.summary(self.store)['items'][0])
        with self.store.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM stock_research_reports').fetchone()[0],1)

    def test_note_and_snapshot_are_atomic(self):
        self.cache()
        with self.store.db() as db:db.execute("CREATE TRIGGER fail_research BEFORE INSERT ON stock_research_reports BEGIN SELECT RAISE(ABORT,'fixture'); END")
        with self.assertRaises(Exception):s.save_thesis(self.store,dict(symbol='TEST',currency='USD',thesis='不得留下半条记录'))
        with self.store.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM stock_research_notes').fetchone()[0],0)

    def test_refresh_and_failures_only_change_research_tables(self):
        before=self.digest()
        with patch('stock_research_data.fetch_research',return_value=self.fixture):s.start_refresh(self.store,background=False)
        self.assertEqual(before,self.digest())
        with patch('stock_research_data.fetch_research',side_effect=ValueError('offline')):s.start_refresh(self.store,background=False)
        self.assertEqual(before,self.digest());self.assertFalse(self.store.stock_analysis_running)
        item=s.summary(self.store)['items'][0]
        self.assertTrue(item['price']['history']);self.assertTrue(any('offline' in g for g in item['gaps']))

    def test_partial_provider_response_preserves_history_and_company_with_dates(self):
        self.cache();partial={**research(),'history':[],'financials':{'reports':[]},'company':{},'errors':['source failed']}
        before=self.digest()
        with patch('stock_research_data.fetch_research',return_value=partial):s.start_refresh(self.store,background=False)
        item=s.summary(self.store)['items'][0]
        self.assertTrue(item['price']['history']);self.assertEqual(item['company']['name'],'合成公司')
        self.assertTrue(item['financials']['reports']);self.assertEqual(before,self.digest())

    def test_identity_only_response_does_not_erase_company_metrics(self):
        prior=research();prior['company'].update(description='完整业务资料',as_of='2026-10-01',metrics={'pe_ttm':dict(value=12,as_of=today())})
        self.cache(prior);fresh=research();fresh['company']={'name':'名称更新','identity_only':True,'as_of':today(),'metrics':{}}
        with patch('stock_research_data.fetch_research',return_value=fresh):s.start_refresh(self.store,background=False)
        company=s.summary(self.store)['items'][0]['company']
        self.assertEqual(company['description'],'完整业务资料');self.assertEqual(company['metrics']['pe_ttm']['value'],12)
        self.assertEqual(company['as_of'],'2026-10-01');self.assertEqual(company['identity_as_of'],today())

    def test_nonempty_older_financial_response_cannot_replace_recent_report(self):
        self.cache();fresh=research();fresh['financials']['reports'][0].update(period_end='2020-12-31',revenue=1)
        with patch('stock_research_data.fetch_research',return_value=fresh):s.start_refresh(self.store,background=False)
        latest=s.summary(self.store)['items'][0]['financials']['latest']
        self.assertEqual(latest['revenue'],120);self.assertNotEqual(latest['period_end'],'2020-12-31')

    def test_ipo_with_200_bars_still_needs_a_year_baseline(self):
        fresh=research();fresh['history']=fresh['history'][-230:]
        price=s._price(fresh,{})
        self.assertIsNone(price['return_1y']);self.assertFalse(price['drawdown_sample_complete'])

    def test_price_without_raw_quote_is_not_available_evidence(self):
        fresh=research()
        for p in fresh['history']:p['raw_close']=None
        self.cache(fresh);item=s.summary(self.store)['items'][0]
        quote=item['evidence'][0];self.assertIsNone(quote['value']);self.assertEqual(quote['status'],'missing')

    def test_newer_history_does_not_regress_and_research_history_is_frozen(self):
        self.cache();s._freeze(self.store,s.summary(self.store)['items'][0])
        old=research(end=(date.fromisoformat(today())-timedelta(days=40)).isoformat())
        with patch('stock_research_data.fetch_research',return_value=old):s.start_refresh(self.store,background=False)
        item=s.summary(self.store)['items'][0]
        self.assertEqual(item['price']['history_date'],self.fixture['history'][-1]['date'])
        self.assertEqual(item['history'][-1]['financials']['latest']['revenue'],120)

    def test_yoy_does_not_mix_currencies_or_noncomparable_periods(self):
        f=research();latest=f['financials']['reports'][0]
        f['financials']['reports'].append({**latest,'currency':'USD','period_end':str(int(latest['period_end'][:4])-1)+latest['period_end'][4:],'revenue':100})
        self.assertIsNone(s._financials(f)['revenue_growth_yoy'])

    def test_schedule_respects_auto_sync_and_persisted_attempt(self):
        from connectors import TZ
        at=datetime(2026,11,8,22,35,tzinfo=TZ)
        s._state(self.store,enabled=True)
        with patch.object(s,'start_refresh') as start:
            self.assertTrue(s.due(self.store,at));self.assertFalse(s.due(self.store,at));start.assert_called_once()
        with self.store.db() as db:self.store.put_setting(db,'auto_sync',False)
        self.assertFalse(s.due(self.store,at+timedelta(days=1)))

    def test_server_bootstraps_research_before_daily_window_without_page_visit(self):
        import stock_research_data
        at=datetime(2026,11,9,8,15,tzinfo=s.TZ);before=self.digest()
        def start(store, **options):
            control=s._load(store)[3]
            self.assertIs(control['enabled'],True)
            self.assertEqual(control['initial_attempt'],at.isoformat(timespec='seconds'))
            self.assertEqual(control['source_schema_attempt'],stock_research_data.SOURCE_SCHEMA_VERSION)
            self.assertNotIn('attempt',control)
        with patch.object(s,'start_refresh',side_effect=start) as refresh:
            self.assertTrue(s.due(self.store,at))
            self.assertFalse(s.due(self.store,at+timedelta(minutes=1)))
            restarted=Store(self.store.path,seed=False)
            self.assertFalse(s.due(restarted,at+timedelta(minutes=2)))
            refresh.assert_called_once_with(self.store,scheduled=True)
        self.assertEqual(before,self.digest())
        with patch.object(s,'start_refresh') as refresh:
            morning=at.replace(hour=9,minute=30)
            self.assertTrue(s.due(restarted,morning))
            self.assertFalse(s.due(restarted,morning+timedelta(minutes=1)))
            self.assertTrue(s.due(restarted,morning.replace(hour=22,minute=30)))
            self.assertEqual(refresh.call_count,2)

    def test_bootstrap_attempt_precedes_failed_start_and_survives_restart(self):
        at=datetime(2026,11,9,22,35,tzinfo=s.TZ)
        with patch.object(s,'start_refresh',side_effect=RuntimeError('synthetic worker start failure')) as refresh:
            with self.assertRaisesRegex(RuntimeError,'synthetic worker'):
                s.due(self.store,at)
            self.assertEqual(s._load(self.store)[3]['attempt'],'2026-11-09/asia')
            restarted=Store(self.store.path,seed=False)
            self.assertFalse(s.due(restarted,at+timedelta(minutes=1)))
            refresh.assert_called_once_with(self.store,scheduled=True)

    def test_bootstrap_respects_explicit_disabled_auto_sync_and_empty_subjects(self):
        at=datetime(2026,11,9,8,15,tzinfo=s.TZ)
        with patch.object(s,'start_refresh') as refresh:
            s._state(self.store,enabled=False)
            self.assertFalse(s.due(self.store,at))
            self.assertFalse(s.due(self.store,at.replace(hour=22,minute=35)))
            with self.store.db() as db:
                db.execute('DELETE FROM stock_research_state')
                self.store.put_setting(db,'auto_sync',False)
            self.assertFalse(s.due(self.store,at));self.assertEqual(s._load(self.store)[3],{})
            with self.store.db() as db:
                self.store.put_setting(db,'auto_sync',True)
                db.execute('UPDATE positions SET active=0')
            self.assertFalse(s.due(self.store,at));self.assertEqual(s._load(self.store)[3],{})
            refresh.assert_not_called()


    def test_unwatched_default_candidate_opens_without_creating_a_financial_record(self):
        before=self.digest();row=s.summary(self.store,'600036.SS','CNY')['items'][0]
        self.assertEqual(row['key'],'600036.SS|CNY')
        self.assertEqual(row['analysis_scope'],'ranking')
        self.assertFalse(row['held']);self.assertFalse(row['watched'])
        self.assertEqual(row['position_ids'],[]);self.assertEqual(row['watch_ids'],[])
        self.assertEqual(row['quality'],'pending')
        self.assertEqual({r['key'] for r in s.summary(self.store)['items']},{'TEST|USD'})
        self.assertEqual(before,self.digest())

    def test_selected_public_refresh_and_thesis_freeze_without_subscribing_all_candidates(self):
        before=self.digest();data=research('600036.SS','CNY')
        with patch('stock_research_data.fetch_research',return_value=data) as fetch:
            s.start_refresh(self.store,{'symbol':'600036.SS','currency':'CNY'},background=False)
        fetch.assert_called_once();self.assertEqual(fetch.call_args.args[:2],('600036.SS','CNY'))
        row=s.summary(self.store,'600036.SS','CNY')['items'][0]
        self.assertTrue(row['price']['history']);self.assertEqual(len(row['history']),1)
        note=s.save_thesis(self.store,dict(symbol='600036.SS',currency='CNY',thesis='榜单个股独立研究'))
        self.assertEqual(note['item']['thesis']['text'],'榜单个股独立研究')
        self.assertFalse(note['item']['held']);self.assertFalse(note['item']['watched'])
        with patch('stock_research_data.fetch_research',return_value=self.fixture) as fetch:
            s.start_refresh(self.store,background=False)
        self.assertEqual([call.args[:2] for call in fetch.call_args_list],[('TEST','USD')])
        self.assertEqual(before,self.digest())

    def test_candidate_allowlist_requires_current_tenant_company_identity(self):
        before=self.digest()
        for symbol,currency in [('UNKNOWN','USD'),('VOO','USD'),('600036.SS','USD')]:
            with self.assertRaises(ValueError):s.summary(self.store,symbol,currency)
            with self.assertRaises(ValueError):s.start_refresh(self.store,{'symbol':symbol,'currency':currency},background=False)
        candidate=research('600112.SS','CNY')
        with self.store.db() as db:
            db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',('600112.SS','CNY',json.dumps(candidate),today(),''))
        self.assertEqual(s.summary(self.store,'600112.SS','CNY')['items'][0]['analysis_scope'],'ranking')
        other=Store(Path(self.tmp.name)/'other.sqlite3',seed=False)
        with self.assertRaises(ValueError):s.summary(other,'600112.SS','CNY')
        with self.store.db() as db:
            db.execute('UPDATE dividend_discovery_cache SET data=?', (json.dumps({**candidate,'security_type':'ETF'}),))
        with self.assertRaisesRegex(ValueError,'非公司股票'):s.summary(self.store,'600112.SS','CNY')
        with self.store.db() as db:
            db.execute('UPDATE dividend_discovery_cache SET data=?',(json.dumps({**candidate,'security_type':None}),))
        with self.assertRaisesRegex(ValueError,'尚未核验'):s.summary(self.store,'600112.SS','CNY')
        self.assertEqual(before,self.digest())

    def test_default_candidate_is_not_allowed_when_provider_identifies_an_etf(self):
        before=self.digest();raw=research('600036.SS','CNY');raw['security_type']='ETF'
        with self.store.db() as db:
            db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',('600036.SS','CNY',json.dumps(raw),today(),''))
        with self.assertRaisesRegex(ValueError,'非公司股票'):s.summary(self.store,'600036.SS','CNY')
        self.assertEqual(before,self.digest())

    def test_candidate_cached_identity_mismatch_does_not_authorize_another_company(self):
        raw=research('OTHER','USD')
        with self.store.db() as db:
            db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',('600036.SS','CNY',json.dumps(raw),today(),''))
        with self.assertRaisesRegex(ValueError,'身份或币种不符'):s.summary(self.store,'600036.SS','CNY')

    def test_pure_candidate_gate_and_cached_company_survive_list_archive_filter(self):
        company=research('600112.SS','CNY')
        self.assertTrue(s._ranking_company_allowed('600036.SS','CNY'))
        self.assertTrue(s._ranking_company_allowed('600112.SS','CNY',company))
        self.assertFalse(s._ranking_company_allowed('600112.SS','CNY'))
        self.assertFalse(s._ranking_company_allowed('600112.SS','CNY',{**company,'currency':'USD'}))
        self.assertFalse(s._ranking_company_allowed('600036.SS','CNY',{},dict(symbol='600036.SS',currency='CNY',security_type='ETF')))
        with self.store.db() as db:
            db.execute('INSERT INTO dividend_discovery_cache VALUES(?,?,?,?,?)',('600112.SS','CNY',json.dumps(company),today(),''))
        with patch('dividend_discovery.candidates',return_value={}):
            item=s.summary(self.store,'600112.SS','CNY')['items'][0]
        self.assertEqual(item['analysis_scope'],'ranking');self.assertFalse(item['watched'])


    def test_default_refresh_uses_research_router_instead_of_direct_app_reader(self):
        with patch('stock_research_data.fetch_research',return_value=self.fixture) as fetch:
            s.start_refresh(self.store,background=False)
        fetch.assert_called_once_with('TEST','USD',None)

    def test_optional_native_failure_keeps_successful_primary_modules(self):
        partial={**research(),'company':{},'events':[]}
        self.store.allow_local_broker=True
        with self.store.db() as db:self.store.put_setting(db,'stock_source','futu')
        before=self.digest()
        with patch('stock_research_data.fetch_research',return_value=partial), patch('native_stock_research.fetch_research',side_effect=RuntimeError('RPC unavailable')):
            s.start_refresh(self.store,background=False)
        item=s.summary(self.store)['items'][0]
        self.assertTrue(item['price']['history']);self.assertTrue(item['financials']['reports'])
        self.assertTrue(any('RPC unavailable' in gap for gap in item['gaps']))
        self.assertEqual(before,self.digest())
        with self.store.db() as db:self.assertEqual(db.execute('SELECT error FROM stock_research_cache').fetchone()[0],'')

    def test_injected_reader_never_calls_native_or_changes_source_settings(self):
        self.store.allow_local_broker=True
        with self.store.db() as db:self.store.put_setting(db,'stock_source','futu')
        partial={**research(),'company':{},'events':[]}
        source=lambda url:None
        with patch('stock_research_data.fetch_research',return_value=partial) as primary, patch('native_stock_research.fetch_research') as native:
            s.start_refresh(self.store,background=False,fetcher=source)
        primary.assert_called_once_with('TEST','USD',source);native.assert_not_called()

    def test_retained_history_and_recent_event_keep_original_provenance(self):
        old=research();history_date=old['history'][-1]['date']
        old['history_source_url']='https://example.invalid/history'
        old['history_meta']=dict(as_of=history_date,source='original raw source',source_url=old['history_source_url'],fetched_at=s.now())
        old['events'][0].update(kind='news',fetched_at=s.now())
        self.cache(old)
        partial={**research(),'history':[],'events':[], 'source_attempts':[
            dict(module='history',status='failed',provider='other source',detail='HTTP Error 403: Forbidden')]}
        with patch('stock_research_data.fetch_research',return_value=partial):s.start_refresh(self.store,background=False)
        item=s.summary(self.store)['items'][0]
        source=next(row for row in item['source_status'] if row['key']=='history')
        self.assertEqual(source['source'],'original raw source');self.assertEqual(source['as_of'],history_date)
        self.assertEqual(source['fetched_at'],old['history_meta']['fetched_at'])
        self.assertEqual(source['status'],'cached')
        self.assertEqual(item['events'][0]['date'],old['events'][0]['date'])
        self.assertEqual(item['events'][0]['url'],old['events'][0]['url'])

    def test_older_or_failed_quote_profile_does_not_override_newer_raw_price(self):
        for profile in (dict(price=999,quote_date=(date.fromisoformat(self.fixture['history'][-1]['date'])-timedelta(days=1)).isoformat()),
                        dict(price=999,quote_date=today(),_error='HTTP Error 403: Forbidden')):
            price=s._price(self.fixture,profile)
            self.assertNotEqual(price['value'],999)
            self.assertEqual(price['date'],self.fixture['history'][-1]['date'])

    def test_snapshot_ignores_acquisition_clock_in_status_and_embedded_evidence(self):
        first=research();first['company']['fetched_at']='2026-11-01T11:00:00+08:00'
        self.cache(first);s._freeze(self.store,s.summary(self.store)['items'][0])
        first['company']['fetched_at']='2026-11-02T11:00:00+08:00'
        first['source_attempts']=[dict(module='company',status='failed',detail='temporary failure')]
        self.cache(first);s._freeze(self.store,s.summary(self.store)['items'][0])
        with self.store.db() as db:self.assertEqual(db.execute('SELECT count(*) FROM stock_research_reports').fetchone()[0],1)

    def test_source_upgrade_refreshes_same_slot_once_and_respects_disabled_sync(self):
        import stock_research_data
        at=datetime(2026,11,9,22,35,tzinfo=s.TZ)
        s._state(self.store,enabled=True,attempt='2026-11-09/asia')
        with patch.object(s,'start_refresh') as start:
            self.assertTrue(s.due(self.store,at));self.assertFalse(s.due(self.store,at))
            start.assert_called_once()
        self.assertEqual(s._load(self.store)[3]['source_schema_attempt'],stock_research_data.SOURCE_SCHEMA_VERSION)
        s._state(self.store,source_schema_attempt='older')
        with self.store.db() as db:self.store.put_setting(db,'auto_sync',False)
        with patch.object(s,'start_refresh') as start:
            self.assertFalse(s.due(self.store,at));start.assert_not_called()

    def test_revenue_growth_requires_same_units_scope_and_provider(self):
        current=self.fixture['financials']['reports'][0]
        previous={**current,'period_end':str(int(current['period_end'][:4])-1)+current['period_end'][4:],'revenue':100}
        for changed in ({'unit':None},{'unit':'ten_thousand_currency_units'},{'scope':'parent'},{'source':'different provider'}):
            with self.subTest(changed=changed):
                reports=[current,{**previous,**changed}]
                self.assertIsNone(s._financials({'financials':{'reports':reports}})['revenue_growth_yoy'])
        self.assertAlmostEqual(s._financials({'financials':{'reports':[current,previous]}})['revenue_growth_yoy'],.2)

    def test_scheduled_research_prepares_public_candidates_without_subscribing(self):
        seed=dict(symbol='600900.SS',currency='CNY',name='公开合成候选')
        before=self.digest()
        def source(symbol,currency,**options):
            self.assertTrue(options['scheduled'])
            return research(symbol,currency)
        with patch('dividend_discovery.candidates',return_value={('600900.SS','CNY'):seed}),patch('stock_research_data.fetch_research',side_effect=source) as fetch:
            s.start_refresh(self.store,background=False,scheduled=True)
        self.assertEqual(fetch.call_count,2)
        self.assertEqual(len(s.summary(self.store)['items']),1)
        candidate=s.summary(self.store,'600900.SS','CNY')['items'][0]
        self.assertTrue(candidate['financials']['reports']);self.assertFalse(candidate['held']);self.assertFalse(candidate['watched'])
        self.assertEqual(before,self.digest())
        with self.store.db() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM stock_research_reports WHERE subject_key='600900.SS|CNY'").fetchone()[0],1)

    def test_new_public_generation_unblocks_missing_annual_without_daily_loop(self):
        import stock_research_data
        old={**research(),'financials':{'reports':[]},'module_checks':{'financials':s.now()}}
        self.cache(old)
        s._state(self.store,enabled=True,attempt='2026-11-09/asia',source_schema_attempt=stock_research_data.SOURCE_SCHEMA_VERSION,
                 cadence_version=s.refresh_policy.VERSION,public_cache_generation='old',public_source_attempt='old')
        at=datetime(2026,11,9,19,tzinfo=s.TZ)
        with patch('dividend_discovery._public_generation',return_value='new'),patch.object(s,'start_refresh') as start:
            self.assertTrue(s.due(self.store,at));self.assertFalse(s.due(self.store,at));start.assert_called_once_with(self.store,scheduled=True)
            self.assertEqual(s._load(self.store)[3]['public_cache_generation'],'old')
        with patch('dividend_discovery._public_generation',return_value='new'),patch('dividend_discovery.candidates',return_value={}),\
             patch('stock_research_data.fetch_research',return_value=research()) as fetch:
            s.start_refresh(self.store,background=False,scheduled=True)
        self.assertIsNone(fetch.call_args.kwargs['previous']['module_checks']['financials'])
        self.assertEqual(s._load(self.store)[3]['public_cache_generation'],'new')

    def test_retained_latest_financial_report_does_not_inherit_new_header_source(self):
        latest={**self.fixture['financials']['reports'][0],'source':'original report','source_url':'https://example.invalid/original'}
        financials=s._financials({'financials':{'reports':[latest],'source':'new incomplete source','source_url':'https://example.invalid/new'}})
        self.assertEqual(financials['source'],'original report')
        self.assertEqual(financials['source_url'],'https://example.invalid/original')


if __name__=='__main__':unittest.main()
