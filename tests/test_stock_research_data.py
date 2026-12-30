import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.parse

import stock_research_data as data

NOW = datetime.now(timezone.utc)
DAY = (NOW-timedelta(days=10)).date()
STAMP = int(datetime.combine(DAY, datetime.min.time(), timezone.utc).timestamp())


def chart(symbol='ORBT', currency='USD'):
    return {'chart': {'result': [{'meta': {'symbol': symbol, 'currency': currency, 'exchangeTimezoneName': 'America/New_York'},
        'timestamp': [STAMP, STAMP+86400], 'indicators': {'quote': [{'close': [100, 102]}],
                                                      'adjclose': [{'adjclose': [90, 91]}]}}], 'error': None}}


def summary(symbol='ORBT', currency='USD', financial_currency='CNY'):
    return {'quoteSummary': {'result': [{'price': {'symbol': symbol, 'currency': currency, 'regularMarketTime': STAMP,
             'longName': 'Orbit Group', 'marketCap': {'raw': 123456}},
        'assetProfile': {'industry': 'Internet Retail', 'sector': 'Consumer Cyclical', 'website': 'https://www.example.invalid/'},
        'summaryDetail': {'trailingPE': {'raw': 15}, 'dividendYield': {'raw': .02}},
        'defaultKeyStatistics': {'priceToBook': {'raw': 2}, 'trailingEps': {'raw': 100}, 'sharesOutstanding': {'raw': 1000}},
        'financialData': {'financialCurrency': financial_currency},
        'incomeStatementHistory': {'incomeStatementHistory': [{'endDate': {'raw': STAMP-3*86400}, 'totalRevenue': {'raw': 1000}, 'netIncome': {'raw': -50}}]},
        'cashflowStatementHistory': {'cashflowStatements': [{'endDate': {'raw': STAMP-3*86400}, 'totalCashFromOperatingActivities': {'raw': 120}}]},
        'calendarEvents': {'earnings': {'earningsDate': [{'raw': int((NOW+timedelta(days=20)).timestamp())}], 'isEarningsDateEstimate': True}}
        }], 'error': None}}


def news():
    return {'news': [{'uuid': 'news-1', 'relatedTickers': ['ORBT'], 'providerPublishTime': STAMP,
                     'title': 'Company report', 'publisher': 'Example publisher', 'link': 'https://example.invalid/news/1'}]}


def timeseries(symbol='ORBT', currency='CNY'):
    return {'timeseries': {'result': [dict(meta=dict(symbol=[symbol], type=[remote]), **{remote: [
        dict(asOfDate=DAY.isoformat(), periodType='12M', currencyCode=currency, reportedValue=dict(raw=value))]})
        for remote, value in [('annualTotalRevenue', 1000), ('annualNetIncome', -50),
                              ('annualOperatingCashFlow', 120), ('annualCapitalExpenditure', -20)]], 'error': None}}


class ResearchTests(unittest.TestCase):
    def fetch(self, chart_data=None, company_data=None, news_data=None):
        def source(url):
            if '/chart/' in url:
                return chart_data if chart_data is not None else chart()
            if '/quoteSummary/' in url:
                return company_data if company_data is not None else summary()
            return news_data if news_data is not None else news()
        return data.fetch_research('ORBT', 'USD', source)

    def test_returns_adjusted_history_and_separate_original_report_currency(self):
        result = self.fetch()
        self.assertEqual(result['history'][0]['close'], 90)
        self.assertEqual(result['history'][0]['raw_close'], 100)
        self.assertEqual(result['financials']['currency'], 'CNY')
        self.assertEqual(result['financials']['latest']['net_income'], -50)
        self.assertEqual(result['financials']['latest']['unit'], 'currency_units')
        self.assertEqual(result['financials']['latest']['capital_expenditure_convention'], 'cash_flow_signed')
        self.assertEqual(result['company']['metrics']['market_cap']['currency'], 'USD')
        self.assertNotIn('trailing_eps', result['company']['metrics'])
        self.assertTrue(all(result['coverage'].values()))

    def test_wrong_identity_cannot_supply_history_company_or_reports(self):
        result = self.fetch(chart_data=chart('AAPL'), company_data=summary('AAPL'))
        self.assertEqual(result['history'], [])
        self.assertEqual(result['company'], {})
        self.assertFalse(result['coverage']['financials'])
        self.assertIn('标的身份', ' '.join(result['errors']))

    def test_duplicate_report_metric_conflict_is_not_silently_overwritten(self):
        payload=summary()
        rows=payload['quoteSummary']['result'][0]['incomeStatementHistory']['incomeStatementHistory']
        rows.append({**copy.deepcopy(rows[0]),'netIncome':{'raw':999}})
        with self.assertRaisesRegex(ValueError,'冲突'):
            data._parse_company(payload,'ORBT','USD','https://example.invalid/financials')

    def test_wrong_quote_currency_does_not_mix_listings(self):
        result = self.fetch(chart_data=chart(currency='HKD'), company_data=summary(currency='HKD'))
        self.assertEqual(result['history'], [])
        self.assertEqual(result['company'], {})
        with self.assertRaisesRegex(ValueError, '币种'):
            data.fetch_research('9990.HK', 'USD', lambda _: None)

    def test_missing_adjustments_do_not_fall_back_to_unadjusted_prices(self):
        payload = chart()
        del payload['chart']['result'][0]['indicators']['adjclose']
        result = self.fetch(chart_data=payload)
        self.assertEqual(result['history'], [])
        self.assertIn('未复权', ' '.join(result['errors']))

    def test_incomplete_today_bar_is_excluded(self):
        payload = chart()
        cutoff = data._day(STAMP, data.ZoneInfo('America/New_York'))
        with patch.object(data, '_completed_cutoff', return_value=cutoff):
            result = self.fetch(chart_data=payload)
        self.assertEqual(len(result['history']), 1)

    def test_quote_summary_denial_preserves_other_successful_sources(self):
        result = self.fetch(company_data={'quoteSummary': {'result': None, 'error': {'code': 'Unauthorized'}}})
        self.assertTrue(result['coverage']['history'])
        self.assertTrue(result['coverage']['events'])
        self.assertFalse(result['coverage']['company'])
        self.assertTrue(result['errors'])

    def test_news_requires_exact_ticker_date_source_and_safe_link(self):
        rows = news()['news']
        for edit in ({'relatedTickers': ['AAPL']}, {'providerPublishTime': None}, {'providerPublishTime': int((NOW+timedelta(days=5)).timestamp())},
                     {'publisher': ''}, {'link': 'javascript:alert(1)'}, {'link': 'https' + chr(58) + '//user:secret' + chr(64) + 'example.invalid/'}):
            row = dict(rows[0]);row.update(edit);rows.append(row)
        result = self.fetch(news_data={'news': rows})
        accepted = [event for event in result['events'] if event['kind'] == 'news']
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0]['symbol'], 'ORBT')

    def test_missing_financial_currency_omits_amounts(self):
        result = self.fetch(company_data=summary(financial_currency=None))
        self.assertEqual(result['financials']['reports'], [])
        self.assertFalse(result['coverage']['financials'])
        self.assertTrue(result['coverage']['company'])

    def test_financial_end_date_is_distinct_from_quote_date(self):
        result = self.fetch()
        report = result['financials']['latest']
        self.assertNotEqual(report['period_end'], result['company']['as_of'])
        self.assertEqual(report['operating_cash_flow'], 120)
        self.assertEqual(report['revenue'], 1000)

    def test_failed_sources_return_gaps_and_no_zero_metrics(self):
        def fail(url):
            raise OSError('public source unavailable')
        result = data.fetch_research('ORBT', 'USD', fail)
        self.assertFalse(any(result['coverage'].values()))
        self.assertEqual(result['company'], {})
        self.assertEqual(result['events'], [])
        self.assertTrue(result['errors'])

    def test_timeseries_supplies_dated_original_currency_annuals_without_quote_summary(self):
        def source(url):
            if '/chart/' in url:
                return chart()
            if '/quoteSummary/' in url:
                return {'quoteSummary': {'result': None, 'error': {'code': 'Unauthorized'}}}
            if '/timeseries/' in url:
                return timeseries()
            return news()
        result = data.fetch_research('ORBT', 'USD', source)
        self.assertTrue(result['coverage']['financials'])
        self.assertFalse(result['coverage']['company'])
        report = result['financials']['latest']
        self.assertEqual(report['currency'], 'CNY')
        self.assertEqual(report['period_type'], 'annual')
        self.assertTrue(report['complete'])
        self.assertEqual(report['capital_expenditure'], -20)
        self.assertIn('公司简介及部分估值接口未取得', ' '.join(result['errors']))
        self.assertNotIn('公司档案／财报未取得', ' '.join(result['errors']))

    def test_timeseries_identity_period_currency_required(self):
        with self.assertRaisesRegex(ValueError, '身份'):
            data._parse_financial_timeseries(timeseries('AAPL'), 'ORBT', 'https://example.invalid')
        for edit in ({'periodType': '3M'}, {'currencyCode': None}, {'asOfDate': '2999-01-01'}):
            payload = timeseries()
            for series in payload['timeseries']['result']:
                remote = series['meta']['type'][0]
                series[remote][0].update(edit)
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                data._parse_financial_timeseries(payload, 'ORBT', 'https://example.invalid')

    def test_timeseries_separates_same_period_different_currencies(self):
        payload = timeseries()
        payload['timeseries']['result'][0]['annualTotalRevenue'][0]['currencyCode'] = 'USD'
        result = data._parse_financial_timeseries(payload, 'ORBT', 'https://example.invalid')
        self.assertIsNone(result['currency'])
        self.assertEqual(len(result['reports']), 2)
        self.assertFalse(any(row['complete'] for row in result['reports']))

    def test_checked_chart_name_is_only_identity_when_profile_denied(self):
        payload = chart()
        payload['chart']['result'][0]['meta'].update(longName='Orbit Group', instrumentType='EQUITY')
        result = self.fetch(chart_data=payload,
                            company_data={'quoteSummary': {'result': None, 'error': {'code': 'Unauthorized'}}})
        self.assertEqual(result['company']['name'], 'Orbit Group')
        self.assertTrue(result['company']['identity_only'])
        self.assertFalse(result['coverage']['company'])
        self.assertEqual(result['company']['metrics'], {})
        self.assertEqual(result['security_type'], 'EQUITY')

    def test_explicit_etf_type_stops_company_research(self):
        payload = chart()
        payload['chart']['result'][0]['meta'].update(longName='Example ETF', instrumentType='ETF')
        calls = []
        def source(url):
            calls.append(url)
            if '/chart/' not in url:
                self.fail('An explicitly non-equity instrument must not get company research')
            return payload
        result = data.fetch_research('ORBT', 'USD', source)
        self.assertEqual(result['security_type'], 'ETF')
        self.assertEqual(result['company'], {})
        self.assertFalse(result['coverage']['company'])
        self.assertFalse(result['coverage']['financials'])
        self.assertTrue(result['coverage']['history'])
        self.assertEqual(len(calls), 1)

    def test_timeseries_conflicting_same_period_currency_field_rejected(self):
        payload = timeseries()
        duplicate = copy.deepcopy(payload['timeseries']['result'][0])
        duplicate['annualTotalRevenue'][0]['reportedValue']['raw'] = 9999
        payload['timeseries']['result'].append(duplicate)
        with self.assertRaisesRegex(ValueError, '冲突'):
            data._parse_financial_timeseries(payload, 'ORBT', 'https://example.invalid')

    def source_urls(self):
        from dividend_stock_data import ANNUAL_TYPES
        chart_url='https://query2.finance.yahoo.com/v8/finance/chart/ORBT?'+urllib.parse.urlencode(
            dict(period1=STAMP-6*366*86400,period2=int(NOW.timestamp())+86400,interval='1d',events='div,splits'))
        annual_url='https://query2.finance.yahoo.com/ws/fundamentals-timeseries/v1/finance/timeseries/ORBT?'+urllib.parse.urlencode(
            dict(symbol='ORBT',type=','.join(ANNUAL_TYPES),period1=STAMP-6*366*86400,period2=int(NOW.timestamp())+86400))
        return chart_url,annual_url

    def test_default_research_reuses_verified_public_originals_with_original_dates(self):
        import dividend_public_cache as cache
        import free_market_sources
        chart_url,annual_url=self.source_urls()
        fetched_at=datetime.now(timezone.utc)-timedelta(hours=5)
        calls=[]
        def denied(url):
            calls.append(url)
            raise OSError('HTTP Error 403: Forbidden')
        with tempfile.TemporaryDirectory() as tmp,patch.object(cache,'DEFAULT_ROOT',Path(tmp)):
            cache.write_payload(chart_url,chart(),fetched_at=fetched_at)
            cache.write_payload(annual_url,timeseries(),fetched_at=fetched_at)
            with patch.object(data,'fetch_json',side_effect=denied), \
                 patch.object(free_market_sources,'_http_get',side_effect=OSError('offline')), \
                 patch.object(free_market_sources.time,'sleep'):
                result=data.fetch_research('ORBT','USD')
            self.assertTrue(result['coverage']['history'])
            self.assertTrue(result['coverage']['financials'])
            self.assertFalse(result['coverage']['company'])
            self.assertFalse(result['coverage']['events'])
            self.assertEqual(result['history'][-1]['date'],data._day(STAMP+86400,data.ZoneInfo('America/New_York')).isoformat())
            self.assertEqual(result['history_source_url'],chart_url)
            self.assertEqual(result['financials']['latest']['source_url'],annual_url)
            self.assertEqual(result['financials']['latest']['field_evidence']['net_income']['source_url'],annual_url)
            self.assertEqual(result['financials']['latest']['currency'],'CNY')
            self.assertTrue(all('/chart/' not in url and '/timeseries/' not in url for url in calls),'cache hits never request those modules upstream')
            sources=[r for r in result['source_attempts'] if r['via']=='public_cache']
            self.assertEqual({r['module'] for r in sources},{'history','financials'})
            self.assertTrue(all(r['fetched_at']==fetched_at.isoformat() for r in sources))
            self.assertEqual(len(result['data_provenance']),2)
            self.assertEqual(len(cache.pending_urls()),0,'fresh originals are reused without scheduling another collection')

    def test_expired_public_originals_are_not_used_when_upstream_denies_access(self):
        import dividend_public_cache as cache
        import free_market_sources
        chart_url,annual_url=self.source_urls()
        with tempfile.TemporaryDirectory() as tmp,patch.object(cache,'DEFAULT_ROOT',Path(tmp)):
            for url,payload in ((chart_url,chart()),(annual_url,timeseries())):
                cache.write_payload(url,payload,fetched_at=datetime.now(timezone.utc)-timedelta(days=15))
            with patch.object(data,'fetch_json',side_effect=AssertionError('Yahoo direct disabled by default')) as direct, \
                 patch.object(free_market_sources,'_http_get',side_effect=OSError('offline')), \
                 patch.object(free_market_sources.time,'sleep'):
                result=data.fetch_research('ORBT','USD')
            direct.assert_not_called()
            self.assertEqual(result['history'],[])
            self.assertEqual(result['financials']['reports'],[])
            self.assertEqual(result['data_provenance'],[])
            yahoo_cache_attempts=[r for r in result['source_attempts']
                                  if r['provider']==data.SOURCE and r['module'] in ('history','financials')]
            yahoo_direct_attempts=[r for r in result['source_attempts']
                                   if r['provider']==data.SOURCE and r['module'] in ('company','events')]
            self.assertTrue(yahoo_cache_attempts)
            self.assertTrue(all(r['status']=='failed' for r in yahoo_cache_attempts))
            self.assertTrue(all('公共原始资料' in r['reason'] for r in yahoo_cache_attempts))
            self.assertTrue(all(r['status']=='not_attempted' for r in yahoo_direct_attempts))
            self.assertFalse(any('403' in err for err in result['errors']))
            self.assertEqual(len(cache.pending_urls()),2)

    def test_tampered_cache_cannot_supply_history(self):
        import dividend_public_cache as cache
        import free_market_sources
        chart_url,_=self.source_urls()
        with tempfile.TemporaryDirectory() as tmp,patch.object(cache,'DEFAULT_ROOT',Path(tmp)):
            path=cache.write_payload(chart_url,chart())
            raw=json.loads(path.read_text());raw['sha256']='0'*64;path.write_text(json.dumps(raw))
            with patch.object(data,'fetch_json',side_effect=OSError('offline')), \
                 patch.object(free_market_sources,'_http_get',side_effect=OSError('offline')), \
                 patch.object(free_market_sources.time,'sleep'):
                result=data.fetch_research('ORBT','USD')
            self.assertFalse(result['coverage']['history'])
            self.assertEqual(result['history'],[])
            self.assertTrue(any('hash' in r['detail'] for r in result['source_attempts'] if r['module']=='history'))

    def test_explicit_fetcher_does_not_implicitly_read_the_public_cache(self):
        with patch.object(data,'fetch_research_json',side_effect=AssertionError('explicit fetcher must be used')):
            result=self.fetch()
        self.assertTrue(result['coverage']['history'])
        self.assertTrue(all(r['via']=='direct' for r in result['source_attempts']))

    def test_research_urls_match_collector_shape_and_exact_annual_field_order(self):
        import dividend_public_cache as cache
        chart_url,annual_url=self.source_urls()
        calls=[]
        def source(url):
            calls.append(url)
            if '/chart/' in url:return chart()
            if '/quoteSummary/' in url:raise OSError('denied')
            if '/timeseries/' in url:return timeseries()
            return news()
        data.fetch_research('ORBT','USD',source)
        actual_chart=next(url for url in calls if '/chart/' in url)
        actual_annual=next(url for url in calls if '/timeseries/' in url)
        self.assertNotIn('range=',actual_chart)
        self.assertEqual(cache.cache_key(actual_chart),cache.cache_key(chart_url))
        self.assertEqual(cache.cache_key(actual_annual),cache.cache_key(annual_url))

    def test_annual_retry_and_source_attempts_distinguish_failure_and_recovery(self):
        def source(url):
            if '/chart/' in url:return chart()
            if '/quoteSummary/' in url:raise OSError('HTTP Error 401: Unauthorized')
            if '/timeseries/' in url:
                if 'query1.' in url:raise OSError('HTTP Error 403: Forbidden')
                return timeseries()
            return {'news':[]}
        result=data.fetch_research('ORBT','USD',source)
        attempts=[r for r in result['source_attempts'] if r['module']=='financials']
        self.assertEqual([r['status'] for r in attempts],['failed','available'])
        self.assertEqual(attempts[1]['data_as_of'],DAY.isoformat())
        self.assertIn('权限',next(r for r in result['source_attempts'] if r['module']=='company')['reason'])
        self.assertEqual(next(r for r in result['source_attempts'] if r['module']=='events')['status'],'empty')
        self.assertFalse(result['coverage']['events'])

    def test_forged_cache_metadata_is_rejected_without_redating_source(self):
        chart_url,_=self.source_urls()
        for marker in ({'fetched_at':NOW.isoformat(),'original_url':chart_url.replace('ORBT','AAPL')},
                       {'fetched_at':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),'original_url':chart_url},
                       {'fetched_at':'2026-01-01T01:00:00','original_url':chart_url}):
            payload=chart();payload['_public_cache']=marker
            with self.subTest(marker=marker):
                result=self.fetch(chart_data=payload)
                self.assertEqual(result['history'],[])
                self.assertEqual(result['data_provenance'],[])
                self.assertTrue(any('公共缓存来源标记' in r['detail'] for r in result['source_attempts'] if r['module']=='history'))

    def test_non_company_type_marks_unattempted_modules_without_requesting_them(self):
        payload=chart();payload['chart']['result'][0]['meta']['instrumentType']='ETF'
        result=self.fetch(chart_data=payload)
        skipped=[r for r in result['source_attempts'] if r['status']=='not_attempted']
        self.assertEqual({r['module'] for r in skipped},{'company','financials','events'})
        self.assertTrue(all(r['fetched_at'] is None for r in skipped))


class SupplementTests(unittest.TestCase):
    def primary(self):
        return dict(symbol='600900.SS',currency='CNY',security_type='EQUITY',history=[{'date':DAY.isoformat(),'close':10}],
                    company={'name':'identity','identity_only':True},financials={'reports':[]},events=[],errors=[
                        '公司档案／财报未取得：HTTP Error 403: Forbidden','年度报表补充未取得：HTTP Error 403: Forbidden'],
                    source_attempts=[],coverage={})

    def supplement(self):
        report=dict(period_end='2025-12-31',period_type='annual',currency='CNY',unit='currency_units',
                    revenue=100,net_income=20,operating_cash_flow=30,capital_expenditure=10,
                    capital_expenditure_convention='outflow_positive')
        return dict(symbol='600900.SS',currency='CNY',security_type='EQUITY',
                    company={'name':'verified company','source':'alternate','source_url':'https://example.invalid/company'},
                    financials={'reports':[report]},events=[],source_attempts=[
                        dict(module='company',status='available',provider='alternate')],errors=[])

    def test_supplement_replaces_missing_whole_modules_and_keeps_primary_history(self):
        original=self.primary();extra=self.supplement();extra['history']=[{'date':'2000-01-01','close':1}]
        data.apply_supplement(original,extra)
        self.assertEqual(original['history'][0]['date'],DAY.isoformat())
        self.assertEqual(original['company']['name'],'verified company')
        self.assertEqual(original['financials']['reports'],extra['financials']['reports'])
        self.assertEqual(original['errors'],[])
        self.assertEqual(len(original['source_attempts']),1)

    def test_identity_or_currency_mismatch_cannot_mutate_primary_evidence(self):
        for field,value in [('symbol','600036.SS'),('currency','USD'),('security_type','ETF')]:
            original=self.primary();before=copy.deepcopy(original);extra=self.supplement();extra[field]=value
            with self.subTest(field=field), self.assertRaises(ValueError):data.apply_supplement(original,extra)
            self.assertEqual(original,before)

    def test_latest_partial_annual_is_not_certified_by_complete_older_report(self):
        original=self.primary();extra=self.supplement()
        old={**extra['financials']['reports'][0],'period_end':'2024-12-31'}
        original['financials']={'reports':[old,{'period_end':'2025-12-31','period_type':'annual','currency':'CNY','revenue':1}]}
        data.apply_supplement(original,extra)
        self.assertEqual(original['financials']['reports'][0],extra['financials']['reports'][0])
        self.assertNotEqual(original['financials']['reports'][0]['revenue'],1)

    def test_complete_primary_annual_and_company_are_not_replaced(self):
        original=self.primary();extra=self.supplement()
        original['financials']=copy.deepcopy(extra['financials']);original['financials']['reports'][0]['revenue']=999
        original['company']={'name':'original company','source':'original'}
        data.apply_supplement(original,extra)
        self.assertEqual(original['financials']['reports'][0]['revenue'],999)
        self.assertEqual(original['company']['name'],'original company')

    def test_older_complete_supplement_cannot_erase_newer_partial_report(self):
        original=self.primary();extra=self.supplement()
        original['financials']={'reports':[dict(period_end='2026-03-31',period_type='annual',revenue=999)]}
        data.apply_supplement(original,extra)
        self.assertEqual(original['financials']['reports'][0]['period_end'],'2026-03-31')
        self.assertEqual(original['financials']['reports'][0]['revenue'],999)

    def test_malformed_optional_module_cannot_partly_mutate_primary(self):
        original=self.primary();before=copy.deepcopy(original);extra=self.supplement()
        extra['financials']={'reports':['invalid row']}
        with self.assertRaises(ValueError):data.apply_supplement(original,extra)
        self.assertEqual(original,before)

    def test_new_annual_is_added_without_erasing_later_quarter(self):
        original=self.primary();extra=self.supplement()
        quarter=dict(period_end='2026-09-30',period_type='quarterly',currency='CNY',revenue=999)
        original['financials']={'reports':[quarter],'source':'primary source'}
        data.apply_supplement(original,extra)
        self.assertEqual(len(original['financials']['reports']),2)
        self.assertEqual(original['financials']['latest'],quarter)
        self.assertEqual(original['financials']['source'],'primary source')
        self.assertTrue(data._complete_annual(original['financials']))

    def test_newer_complete_annual_is_added_even_if_older_primary_is_complete(self):
        original=self.primary();extra=self.supplement()
        original['financials']={'reports':[{**extra['financials']['reports'][0],'period_end':'2024-12-31'}]}
        data.apply_supplement(original,extra)
        self.assertEqual(original['financials']['latest']['period_end'],'2025-12-31')
        self.assertEqual(len(original['financials']['reports']),2)

    def test_different_partial_fields_cannot_erase_primary_same_period(self):
        original=self.primary();extra=self.supplement()
        primary={**extra['financials']['reports'][0],'operating_cash_flow':None,'capital_expenditure':None}
        original['financials']={'reports':[primary]}
        extra['financials']['reports'][0].update(revenue=None,net_income=None)
        data.apply_supplement(original,extra)
        self.assertEqual(original['financials']['reports'],[primary])

    def test_announcement_index_does_not_resolve_missing_verified_media_news(self):
        # When Yahoo direct news is explicitly enabled, an announcement index does not claim media news coverage.
        with patch.object(data,'YAHOO_DIRECT_ENABLED',True):
            original=self.primary();original['errors'].append('公开新闻未取得：HTTP Error 403: Forbidden')
            extra=self.supplement();extra['events']=[dict(id='one',symbol='600900.SS',kind='announcement_index',date=DAY.isoformat())]
            data.apply_supplement(original,extra)
            self.assertTrue(original['coverage']['events'])
            self.assertTrue(any('公开新闻未取得' in error for error in original['errors']))
        # When Yahoo direct is disabled (default), Eastmoney/CNINFO announcements clear stale Yahoo 403 news errors.
        with patch.object(data,'YAHOO_DIRECT_ENABLED',False):
            original=self.primary();original['errors'].append('公开新闻未取得：HTTP Error 403: Forbidden')
            extra=self.supplement();extra['events']=[dict(id='one',symbol='600900.SS',kind='announcement_index',date=DAY.isoformat())]
            data.apply_supplement(original,extra)
            self.assertTrue(original['coverage']['events'])
            self.assertFalse(any('公开新闻未取得' in error for error in original['errors']))

    def test_explicit_reader_never_accesses_alternate_implicitly(self):
        def offline(url):raise OSError('HTTP Error 403: Forbidden')
        with patch('a_share_research.fetch_research') as alternate:
            result=data.fetch_research('600900.SS','CNY',offline)
        alternate.assert_not_called();self.assertEqual(result['history'],[])

    def test_failed_alternate_keeps_successful_primary_history_and_diagnostics(self):
        def source(url):
            if '/chart/' in url:return chart('600900.SS','CNY')
            raise OSError('HTTP Error 403: Forbidden')
        with patch('a_share_research.fetch_research',side_effect=RuntimeError('alternate temporarily unavailable')):
            result=data.fetch_research('600900.SS','CNY',source,alternate_fetcher=lambda url:None)
        self.assertTrue(result['history']);self.assertTrue(result['coverage']['history'])
        self.assertTrue(any('alternate temporarily unavailable' in error for error in result['errors']))
        self.assertTrue(any(attempt.get('detail')=='alternate temporarily unavailable' for attempt in result['source_attempts']))


class ScheduledModuleCacheTests(unittest.TestCase):
    def setUp(self):
        self.at=datetime.now(timezone.utc).replace(microsecond=0)
        self.calls=[]

    def reader(self,url):
        self.calls.append(url)
        if '/chart/' in url:return chart()
        if '/quoteSummary/' in url:
            value=summary()
            value['quoteSummary']['result'][0]['cashflowStatementHistory']['cashflowStatements'][0]['capitalExpenditures']={'raw':-20}
            return value
        if '/timeseries/' in url:return timeseries()
        return news()

    def fetch(self,at=None,**kw):
        with patch.object(data,'_check_now',return_value=at or self.at):
            return data.fetch_research('ORBT','USD',self.reader,**kw)

    def test_daily_history_and_unchanged_low_frequency_evidence_before_deadline(self):
        previous=self.fetch();self.calls=[];saved=copy.deepcopy(previous)
        result=self.fetch(self.at+timedelta(hours=23,minutes=59),previous=previous,scheduled=True)
        self.assertEqual(len(self.calls),1);self.assertIn('/chart/',self.calls[0])
        self.assertEqual(result['deferred_modules'],['company','financials','events'])
        for module in result['deferred_modules']:
            self.assertEqual(result[module],previous[module])
            self.assertEqual(result['module_checks'][module],previous['module_checks'][module])
            retained=[attempt for attempt in result['source_attempts'] if attempt['module']==module]
            self.assertTrue(retained);self.assertTrue(all(attempt['via']=='cache' for attempt in retained))
        self.assertEqual(result['financials']['latest']['field_evidence'],previous['financials']['latest']['field_evidence'])
        self.assertEqual(previous,saved,'reuse never mutates the saved user cache')

    def test_news_rechecks_at_exactly_24h_without_rechecking_company_or_reports(self):
        previous=self.fetch();self.calls=[]
        result=self.fetch(self.at+timedelta(days=1),previous=previous,scheduled=True)
        self.assertEqual(result['deferred_modules'],['company','financials'])
        self.assertTrue(any('/search?' in url for url in self.calls))
        self.assertFalse(any('/quoteSummary/' in url or '/timeseries/' in url for url in self.calls))
        self.assertEqual(result['module_checks']['company'],previous['module_checks']['company'])
        self.assertNotEqual(result['module_checks']['events'],previous['module_checks']['events'])

    def test_complete_company_and_annual_reports_recheck_at_exactly_seven_days(self):
        previous=self.fetch();previous['module_checks']['events']=(self.at+timedelta(days=6,hours=23)).isoformat()
        self.calls=[];before=self.fetch(self.at+timedelta(days=7,seconds=-1),previous=previous,scheduled=True)
        self.assertEqual(before['deferred_modules'],['company','financials','events'])
        self.assertEqual(len(self.calls),1)
        self.calls=[];result=self.fetch(self.at+timedelta(days=7),previous=previous,scheduled=True)
        self.assertEqual(result['deferred_modules'],['events'])
        self.assertTrue(any('/quoteSummary/' in url for url in self.calls))
        self.assertFalse(any('/search?' in url for url in self.calls))
        self.assertEqual(result['events'],previous['events'])

    def test_failed_checks_keep_diagnostics_and_back_off_for_one_day(self):
        def denied(url):raise OSError('HTTP Error 403: Forbidden')
        with patch.object(data,'_check_now',return_value=self.at):previous=data.fetch_research('ORBT','USD',denied)
        self.calls=[];result=self.fetch(self.at+timedelta(hours=23),previous=previous,scheduled=True)
        self.assertEqual(len(self.calls),1);self.assertEqual(len(result['deferred_modules']),3)
        self.assertTrue(any('403' in attempt.get('detail','') for attempt in result['source_attempts']))
        self.assertEqual(result['module_checks']['company'],previous['module_checks']['company'])
        self.calls=[];result=self.fetch(self.at+timedelta(days=1),previous=previous,scheduled=True)
        self.assertEqual(result['deferred_modules'],[]);self.assertTrue(any('/quoteSummary/' in url for url in self.calls))

    def test_partial_or_recently_failed_annual_data_retries_after_one_day(self):
        previous=self.fetch()
        for mode in ('partial','failed'):
            candidate=copy.deepcopy(previous)
            if mode=='partial':candidate['financials']['reports'][0].pop('capital_expenditure')
            else:candidate['module_check_status']['financials']='failed'
            self.calls=[];result=self.fetch(self.at+timedelta(days=1),previous=candidate,scheduled=True)
            self.assertNotIn('financials',result['deferred_modules'])
            self.assertTrue(any('/quoteSummary/' in url for url in self.calls))

    def test_wrong_identity_invalid_clock_and_manual_actions_never_reuse(self):
        previous=self.fetch()
        candidates=[{**previous,'symbol':'US.ORBT'},{**previous,'currency':'HKD'},
                    {**previous,'module_checks':{module:'yesterday' for module in ('company','financials','events')}}]
        for candidate in candidates:
            self.calls=[];result=self.fetch(previous=candidate,scheduled=True)
            self.assertEqual(result['deferred_modules'],[]);self.assertTrue(any('/quoteSummary/' in url for url in self.calls))
        self.calls=[];result=self.fetch(previous=previous,scheduled=False)
        self.assertEqual(result['deferred_modules'],[]);self.assertTrue(any('/search?' in url for url in self.calls))

    def test_provenance_accepts_week_old_annual_but_never_week_old_chart(self):
        import dividend_public_cache as cache
        chart_url,annual_url=ResearchTests().source_urls()
        stamp=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()
        self.assertEqual(data._cache_provenance({'_public_cache':{'original_url':annual_url,'fetched_at':stamp}},annual_url)['fetched_at'],stamp)
        with self.assertRaisesRegex(ValueError,'缓存'):
            data._cache_provenance({'_public_cache':{'original_url':chart_url,'fetched_at':stamp}},chart_url)


if __name__ == '__main__':
    unittest.main()
