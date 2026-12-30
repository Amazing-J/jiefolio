"""Source clocks and owners must follow evidence, never the latest attempt."""
from datetime import datetime, timezone, timedelta
import copy
import json
import unittest
from unittest.mock import patch

import research_source_status as status

AT=datetime(2026,11,9,12,tzinfo=timezone(timedelta(hours=8)))
HISTORY='https://query1.finance.yahoo.com/v8/finance/chart/TEST?period1=1&period2=2'
COMPANY='https://example.invalid/company'
FINANCIAL='https://example.invalid/report-2025'
NEWS='https://publisher.example.invalid/article'
FETCHED='2026-11-09T10:00:00+08:00'


def fixture():
    research={'source':'Yahoo public','source_url':'https://example.invalid/TEST','_fetched_at':'2026-11-09T11:59:00+08:00',
              'history_meta':{'source':'Yahoo public','source_url':HISTORY,'as_of':'2026-11-09'},
              'history_source_url':HISTORY,'errors':[],'source_attempts':[]}
    price={'history_date':'2026-11-09','history':[{'date':'2026-11-09','close':20}],'quality':'available'}
    financials={'reports':[{'period_end':'2025-12-31','period_type':'annual','currency':'CNY','unit':'currency_units',
        'revenue':100,'net_income':20,'operating_cash_flow':30,'capital_expenditure':-5,
        'source':'Company reports','source_url':FINANCIAL}]}
    company={'name':'A company','sector':'Technology','as_of':'2026-11-09','source':'Company profile','source_url':COMPANY}
    events=[{'kind':'news','date':'2026-11-08','source':'Original publisher','url':NEWS}]
    return research,dict(price=price,financials=financials,company=company,events=events)


def attempt(module,url,day,**edit):
    return dict(module=module,provider='Attempted provider',source_url=url,status='available',
                data_as_of=day,fetched_at=FETCHED,via='direct',**edit)


def two_api_financials(report):
    income='https://reports.example.invalid/annual/income'
    cash='https://reports.example.invalid/annual/cashflow'
    report['source']='Public annual reports';report['source_url']=income
    report['field_evidence']={}
    for field in status.AMOUNTS:
        if field not in report:continue
        report['field_evidence'][field]=dict(value=report[field],source='Public annual reports',
            source_url=income if field in ('revenue','net_income','operating_income') else cash,
            period_end=report['period_end'],currency=report['currency'],unit=report['unit'])
    return income,cash


class SourceStatusTests(unittest.TestCase):
    def setUp(self):
        self.clock=patch.object(status,'_now',return_value=AT);self.clock.start()
        self.addCleanup(self.clock.stop)

    def result(self,research,kwargs):
        before=copy.deepcopy((research,kwargs))
        result=status.build(research,**kwargs)
        self.assertEqual((research,kwargs),before)
        json.dumps(result,allow_nan=False)
        self.assertEqual([r['key'] for r in result],['history','company','financials','events'])
        return {r['key']:r for r in result}

    def test_four_used_sources_have_independent_dates_and_clocks(self):
        r,k=fixture()
        r['source_attempts']=[attempt('history',HISTORY,'2026-11-09'),attempt('company',COMPANY,'2026-11-09'),
                              attempt('financials',FINANCIAL,'2025-12-31'),attempt('events',NEWS,'2026-11-08')]
        got=self.result(r,k)
        self.assertTrue(all(v['status']=='available' for v in got.values()))
        self.assertEqual(got['financials']['as_of'],'2025-12-31')
        self.assertEqual(got['financials']['source'],'Company reports')
        self.assertEqual(got['events']['source'],'Original publisher')
        self.assertEqual(got['events']['as_of'],'2026-11-08')

    def test_no_attempt_old_records_are_cached_not_just_fetched(self):
        r,k=fixture();got=self.result(r,k)
        self.assertTrue(all(v['status']=='cached' for v in got.values()))
        self.assertTrue(all(v['fetched_at'] is None for v in got.values()))
        self.assertEqual(got['history']['as_of'],'2026-11-09')

    def test_all_403_failures_show_attempted_provider_without_fabricating_data(self):
        r,k=fixture();k=dict(price={},company={},financials={},events=[])
        r['source_attempts']=[dict(module=key,provider='Yahoo public',source_url='https://query1.finance.yahoo.com/'+key,
            status='failed',reason='公开接口拒绝访问',detail='HTTP Error 403: Forbidden',fetched_at=None) for key in status.LABELS]
        got=self.result(r,k)
        self.assertTrue(all(v['status']=='blocked' for v in got.values()))
        self.assertTrue(all(v['source']=='Yahoo public' for v in got.values()))
        self.assertTrue(all(v['as_of'] is None and v['fetched_at'] is None for v in got.values()))
        self.assertTrue(all(any('403' in d for d in v['diagnostics']) for v in got.values()))

    def test_retained_data_keeps_its_owner_date_and_unknown_fetch_time_after_failure(self):
        r,k=fixture();k['price']['history_date']='2026-11-06';k['price']['history'][0]['date']='2026-11-06'
        r['history_meta']['as_of']='2026-11-06'
        r['source_attempts']=[dict(module='history',provider='Different source',source_url='https://other.example.invalid/new',
            data_as_of='2026-11-09',status='failed',detail='403 Forbidden',fetched_at=FETCHED)]
        got=self.result(r,k)['history']
        self.assertEqual(got['status'],'cached');self.assertEqual(got['source'],'Yahoo public')
        self.assertEqual(got['source_url'],HISTORY);self.assertEqual(got['as_of'],'2026-11-06')
        self.assertIsNone(got['fetched_at']);self.assertTrue(any('403' in d for d in got['diagnostics']))

    def test_failed_primary_cannot_hide_successful_alternate_source(self):
        r,k=fixture();r['source_attempts']=[
            dict(module='company',provider='Yahoo public',source_url='https://bad.example.invalid',status='failed',detail='403 Forbidden'),
            attempt('company',COMPANY,'2026-11-09')]
        got=self.result(r,k)['company']
        self.assertEqual(got['status'],'available');self.assertEqual(got['source'],'Company profile')
        self.assertEqual(got['fetched_at'],FETCHED);self.assertTrue(any('403' in d for d in got['diagnostics']))

    def test_history_and_financial_staleness_use_data_dates(self):
        r,k=fixture()
        k['price'].update(history_date='2026-10-01',history=[{'date':'2026-10-01','close':20}])
        r['history_meta']['as_of']='2026-10-01'
        k['financials']['reports'][0]['period_end']='2020-12-31'
        r['source_attempts']=[attempt('history',HISTORY,'2026-10-01'),attempt('financials',FINANCIAL,'2020-12-31')]
        got=self.result(r,k)
        self.assertEqual(got['history']['status'],'stale')
        self.assertEqual(got['financials']['status'],'stale')
        self.assertEqual(got['financials']['as_of'],'2020-12-31')

    def test_identity_only_company_is_partial_even_when_fetch_succeeded(self):
        r,k=fixture();k['company']['identity_only']=True
        r['source_attempts']=[attempt('company',COMPANY,'2026-11-09')]
        self.assertEqual(self.result(r,k)['company']['status'],'partial')

    def test_calendar_and_announcement_index_are_not_complete_news(self):
        for kind in ('earnings_calendar','announcement_index'):
            r,k=fixture();k['events']=[dict(kind=kind,date='2026-11-08',source='Index',url=NEWS)]
            r['source_attempts']=[attempt('events',NEWS,'2026-11-08')]
            with self.subTest(kind=kind):
                got=self.result(r,k)['events'];self.assertEqual(got['status'],'partial')
                self.assertIn('原文',got['reason'])

    def test_news_feed_clock_needs_article_membership_not_just_same_day(self):
        r,k=fixture();a=attempt('events','https://feed.example.invalid/search','2026-11-08')
        r['source_attempts']=[a]
        self.assertEqual(self.result(r,k)['events']['status'],'cached')
        a['evidence_urls']=[NEWS]
        got=self.result(r,k)['events']
        self.assertEqual(got['status'],'available');self.assertEqual(got['source'],'Original publisher')
        self.assertEqual(got['source_url'],NEWS);self.assertEqual(got['fetched_at'],FETCHED)

    def test_invalid_future_or_naive_fetched_time_stays_unknown(self):
        for fetched in ('2026-11-10T10:00:00+08:00','2026-11-09T10:00:00',True,float('nan')):
            r,k=fixture();a=attempt('history',HISTORY,'2026-11-09');a['fetched_at']=fetched;r['source_attempts']=[a]
            with self.subTest(fetched=fetched):
                got=self.result(r,k)['history'];self.assertIsNone(got['fetched_at'])
                self.assertTrue(any('采集时间' in d for d in got['diagnostics']))

    def test_newer_fetch_of_an_older_report_does_not_update_retained_report_clock(self):
        r,k=fixture();r['source_attempts']=[attempt('financials',FINANCIAL,'2024-12-31')]
        got=self.result(r,k)['financials']
        self.assertEqual(got['as_of'],'2025-12-31');self.assertIsNone(got['fetched_at'])
        self.assertEqual(got['status'],'cached')

    def test_provenance_without_data_date_does_not_certify_selected_version(self):
        r,k=fixture();r['data_provenance']=[dict(module='history',original_url=HISTORY,fetched_at=FETCHED)]
        got=self.result(r,k)['history']
        self.assertEqual(got['status'],'cached');self.assertEqual(got['via'],'public_cache')
        self.assertIsNone(got['fetched_at'])
        r['data_provenance'][0]['data_as_of']='2026-11-09'
        self.assertEqual(self.result(r,k)['history']['fetched_at'],FETCHED)

    def test_public_cache_attempt_preserves_original_fetch_time(self):
        r,k=fixture();a=attempt('history',HISTORY,'2026-11-09');a.update(via='public_cache',fetched_at='2026-11-08T08:00:00+08:00')
        r['source_attempts']=[a];got=self.result(r,k)['history']
        self.assertEqual(got['status'],'cached');self.assertEqual(got['fetched_at'],'2026-11-08T08:00:00+08:00')

    def test_multiple_financial_field_owners_are_not_relabelled_as_the_newest_provider(self):
        r,k=fixture();report=k['financials']['reports'][0];report['field_evidence']={}
        for index,key in enumerate(status.AMOUNTS):
            if key not in report:continue
            report['field_evidence'][key]=dict(value=report[key],source='Older provider' if index else 'Newer provider',
                source_url='https://old.example.invalid' if index else 'https://new.example.invalid',period_end=report['period_end'],
                currency='CNY',unit='currency_units')
        r['source_attempts']=[attempt('financials','https://new.example.invalid','2025-12-31')]
        got=self.result(r,k)['financials']
        self.assertIn('Older provider',got['source']);self.assertIn('Newer provider',got['source'])
        self.assertIsNone(got['source_url']);self.assertIsNone(got['fetched_at']);self.assertEqual(got['status'],'partial')

    def test_complete_same_provider_annual_report_keeps_both_api_links_and_source_clocks(self):
        r,k=fixture();income,cash=two_api_financials(k['financials']['reports'][0])
        r['source_attempts']=[
            dict(module='financials',provider='Yahoo public',source_url=FINANCIAL,status='failed',
                 detail='HTTP Error 403: Forbidden'),
            attempt('financials',income,'2025-12-31'),attempt('financials',cash,'2025-12-31')]
        r['source_attempts'][1]['fetched_at']='2026-11-09T09:00:00+08:00'
        got=self.result(r,k)['financials']
        self.assertEqual(got['status'],'available');self.assertEqual(got['source'],'Public annual reports')
        self.assertEqual(got['source_url'],income);self.assertEqual(got['as_of'],'2025-12-31')
        self.assertEqual(got['fetched_at'],FETCHED)
        self.assertEqual(got['fetched_at_basis'],'latest_recorded_source_time')
        links={entry['source_url']:entry for entry in got['source_links']}
        self.assertEqual(set(links),{income,cash})
        self.assertEqual(links[income]['fields'],['revenue','net_income'])
        self.assertEqual(links[cash]['fields'],['operating_cash_flow','capital_expenditure'])
        self.assertEqual(links[income]['fetched_at'],'2026-11-09T09:00:00+08:00')
        self.assertEqual(links[cash]['fetched_at'],FETCHED)
        self.assertTrue(all(entry['as_of']=='2025-12-31' for entry in links.values()))
        self.assertTrue(any('403' in entry for entry in got['diagnostics']))

    def test_unmatched_retained_api_cannot_borrow_other_api_new_fetch_time(self):
        r,k=fixture();report=k['financials']['reports'][0];income,cash=two_api_financials(report)
        previous='2026-11-06T09:00:00+08:00'
        for field in ('operating_cash_flow','capital_expenditure'):
            report['field_evidence'][field]['fetched_at']=previous
        r['source_attempts']=[attempt('financials',income,'2025-12-31'),
                              attempt('financials',cash,'2024-12-31')]
        got=self.result(r,k)['financials'];links={entry['source_url']:entry for entry in got['source_links']}
        self.assertEqual(got['status'],'cached');self.assertIsNone(got['fetched_at'])
        self.assertIsNone(got['fetched_at_basis'])
        self.assertEqual(links[income]['fetched_at'],FETCHED)
        self.assertEqual(links[cash]['fetched_at'],previous)
        self.assertEqual(links[cash]['as_of'],'2025-12-31');self.assertEqual(links[cash]['status'],'cached')

    def test_multilink_aggregate_time_is_unknown_if_one_api_clock_is_unknown(self):
        r,k=fixture();income,cash=two_api_financials(k['financials']['reports'][0])
        r['source_attempts']=[attempt('financials',income,'2025-12-31'),attempt('financials',cash,'2025-12-31')]
        r['source_attempts'][1]['fetched_at']=True
        got=self.result(r,k)['financials']
        self.assertEqual(got['status'],'available');self.assertIsNone(got['fetched_at'])
        self.assertIsNone(got['source_links'][1]['fetched_at'])
        self.assertTrue(any('采集时间' in entry for entry in got['diagnostics']))

    def test_adapter_error_alias_and_unsupported_reason_remain_in_diagnostics(self):
        r,k=fixture();k['company']={}
        r['source_attempts']=[dict(module='company',source='Public adapter',source_url=COMPANY,
            status='failed',error='HTTP Error 403: Forbidden')]
        got=self.result(r,k)['company']
        self.assertEqual(got['status'],'blocked')
        self.assertTrue(any('403' in entry for entry in got['diagnostics']))
        r['source_attempts'][0].update(status='not_supported',error='没有公开公司档案接口')
        got=self.result(r,k)['company']
        self.assertEqual(got['status'],'missing')
        self.assertTrue(any('没有公开公司档案接口' in entry for entry in got['diagnostics']))

    def test_explicit_missing_field_owner_cannot_borrow_whole_report_source(self):
        r,k=fixture();report=k['financials']['reports'][0];report['field_evidence']={}
        got=self.result(r,k)['financials']
        self.assertEqual(got['status'],'partial');self.assertIsNone(got['source']);self.assertIsNone(got['source_url'])

    def test_thesis_gap_is_not_a_source_failure_and_unsafe_urls_are_not_emitted(self):
        r,k=fixture();r['errors']=['尚未填写持有理由，无法自动核验原始判断']
        k['company']['source_url']='javascript:alert(1)'
        k['events'][0]['url']='https' + chr(58) + '//user:password' + chr(64) + 'example.invalid/article'
        got=self.result(r,k)
        self.assertEqual(got['history']['diagnostics'],[])
        self.assertEqual(got['company']['status'],'partial');self.assertIsNone(got['company']['source_url'])
        self.assertEqual(got['events']['status'],'partial');self.assertIsNone(got['events']['source_url'])

    def test_future_data_dates_do_not_become_current_dates(self):
        r,k=fixture();k['company']['as_of']='2026-11-10';k['financials']['reports'][0]['period_end']='2027-12-31'
        got=self.result(r,k)
        self.assertIsNone(got['company']['as_of']);self.assertEqual(got['company']['status'],'partial')
        self.assertIsNone(got['financials']['as_of']);self.assertTrue(got['financials']['diagnostics'])

    def test_invalid_amounts_and_price_conflicts_do_not_claim_available_sources(self):
        r,k=fixture();k['price']={'quality':'conflict','error':{'bad':float('inf')},'history':[]}
        for key in status.AMOUNTS:k['financials']['reports'][0][key]=True if key=='revenue' else float('inf')
        got=self.result(r,k)
        self.assertEqual(got['history']['status'],'error')
        self.assertNotIn(got['financials']['status'],('available','cached'))
