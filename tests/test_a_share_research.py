"""Synthetic public-source contracts; never accesses accounts or the network."""
import copy
from datetime import date, datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import a_share_research as data
import stock_financial_review

AT = date(2026, 11, 9)


def payload(rows):
    return {'success': True, 'result': {'data': rows}}


def row(code='600900', **values):
    return dict(SECUCODE=code+'.SH', SECURITY_CODE=code, SECURITY_TYPE_CODE='058001001',
                SECURITY_NAME_ABBR='合成电力' if code == '600900' else '合成银行',
                ORG_TYPE='通用' if code == '600900' else '银行', CURRENCY='CNY', **values)


def profile(code='600900'):
    return payload([row(code, SECURITY_TYPE='A股', ORG_NAME='合成公司股份有限公司',
        BOARD_NAME_1LEVEL='公用事业' if code == '600900' else '银行',
        BOARD_NAME_2LEVEL='电力' if code == '600900' else '银行Ⅱ',
        ORG_PROFIE='合成公司业务说明', ORG_WEB='www.example.invalid', MAIN_BUSINESS='公开样例业务')])


def income(code='600900'):
    return payload([row(code, REPORT_DATE='2025-12-31 00:00:00', REPORT_TYPE='年报',
        NOTICE_DATE='2026-04-30 00:00:00', TOTAL_OPERATE_INCOME=200, NETPROFIT=40, PARENT_NETPROFIT=35)])


def cashflow(code='600900'):
    return payload([row(code, REPORT_DATE='2025-12-31 00:00:00', REPORT_TYPE='年报',
        NOTICE_DATE='2026-04-30 00:00:00', NETPROFIT=40, NETCASH_OPERATE=80, CONSTRUCT_LONG_ASSET=20)])


def notices(code='600900'):
    return {'success': 1, 'data': {'list': [dict(codes=[dict(stock_code=code)],
        art_code='AN202611021831317245', notice_date='2026-11-03 00:00:00',
        display_time='2026-11-02 16:26:51:204', title='合成公司:公告索引样例')]}}


class ShareSourceTests(unittest.TestCase):
    def source(self, code='600900', **overrides):
        responses = {'RPT_F10_ORG_BASICINFO': profile(code), 'RPT_F10_FINANCE_GINCOME': income(code),
                     'RPT_F10_FINANCE_GCASHFLOW': cashflow(code), 'RPT_F10_FINANCE_BCASHFLOW': cashflow(code),
                     'events': notices(code)}
        responses.update(overrides)
        self.urls = []

        def fetch(url):
            self.urls.append(url)
            parsed = urlsplit(url)
            key = parse_qs(parsed.query).get('reportName', ['events'])[0]
            value = responses[key]
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        return fetch

    def test_company_annual_cashflow_and_precise_announcement_are_available(self):
        result = data.fetch_research('600900.SS', 'CNY', self.source(), as_of=AT)
        self.assertEqual(len(self.urls), 4)
        self.assertEqual(result['security_type'], 'EQUITY')
        self.assertEqual(result['company']['sector'], '公用事业')
        self.assertIsNone(result['company']['as_of'], 'fetch time is not an effective company date')
        self.assertEqual(result['company']['website'], 'https://www.example.invalid')
        self.assertTrue(result['coverage']['financials'])
        self.assertEqual(next(a for a in result['source_attempts'] if a.get('dataset')=='income')['date'],'2025-12-31')
        self.assertEqual(next(a for a in result['source_attempts'] if a.get('dataset')=='income')['data_as_of'],'2025-12-31')
        self.assertTrue(all(a['provider']==a['source'] and a['via']=='direct' for a in result['source_attempts']))
        self.assertIsNone(result['source_attempts'][0]['data_as_of'], 'an undated profile does not inherit a report or fetch date')
        self.assertFalse(result['coverage']['history'])
        report = result['financials']['latest']
        self.assertEqual(report['net_income'], 40)
        self.assertEqual(report['parent_net_income'], 35)
        self.assertEqual(report['currency'], 'CNY')
        self.assertEqual(report['unit'], 'currency_units')
        self.assertEqual(report['capital_expenditure_convention'], 'outflow_positive')
        self.assertEqual(report['published_at'], '2026-04-30')
        self.assertNotIn('period_start', report, 'a complete period start is never invented')
        self.assertEqual(report['field_evidence']['net_income']['provider_field'], 'NETPROFIT')
        self.assertEqual(report['field_evidence']['capital_expenditure']['provider_field'], 'CONSTRUCT_LONG_ASSET')
        self.assertNotEqual(report['field_evidence']['net_income']['source_url'], report['field_evidence']['operating_cash_flow']['source_url'])
        review = stock_financial_review.build(result['financials'], result['company'], as_of=AT)
        self.assertEqual(review['status'], 'calculated')
        self.assertEqual([c['value'] for c in review['checks']], [.2, 2, 60])
        event = result['events'][0]
        self.assertEqual(event['symbol'], '600900.SS')
        self.assertEqual(event['date'], '2026-11-03', 'notice date, not discovery timestamp')
        self.assertEqual(event['kind'], 'announcement_index')
        self.assertFalse(event['original_verified'])
        self.assertEqual(result['source_attempts'][-1]['status'], 'partial')
        self.assertEqual(result['source_attempts'][-1]['data_as_of'],'2026-11-03')
        self.assertEqual(result['source_attempts'][-1]['evidence_urls'],[event['url']])
        self.assertIn('原文', result['source_attempts'][-1]['error'])
        json.dumps(result, allow_nan=False)

    def test_bank_uses_bank_statement_but_generic_cashflow_review_abstains(self):
        result = data.fetch_research('600036.SS', 'CNY', self.source('600036'), as_of=AT)
        self.assertTrue(any('BCASHFLOW' in url for url in self.urls))
        self.assertFalse(any('GCASHFLOW' in url for url in self.urls))
        review = stock_financial_review.build(result['financials'], result['company'], as_of=AT)
        self.assertTrue(all(c['status'] == 'not_applicable' for c in review['checks'][1:]))

    def test_wrong_market_or_injected_symbols_never_fetch(self):
        for symbol, currency in [('600900.SS', 'USD'), ('000001.SS', 'CNY'), ('600900.SZ', 'CNY'),
                                 ('600900.SS?x=1', 'CNY'), ('0005.HK', 'HKD'), (None, 'CNY')]:
            calls=[]
            with self.subTest(symbol=symbol, currency=currency), self.assertRaises(ValueError):
                data.fetch_research(symbol, currency, lambda u: calls.append(u), as_of=AT)
            self.assertEqual(calls, [])

    def test_source_contract_rejects_wrong_code_exchange_and_nonstock(self):
        for field, value in [('SECURITY_CODE', '600036'), ('SECUCODE', '600900.SZ'),
                             ('SECURITY_TYPE_CODE', 'ETF')]:
            raw = income();raw['result']['data'][0][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                data._rows(raw, '600900', '600900.SH')
        raw=profile();raw['result']['data'][0]['SECURITY_TYPE']='ETF'
        with self.assertRaises(ValueError):data._company(raw['result']['data'],'https://example.invalid/profile','observed')

    def test_quarterly_future_undated_and_non_annual_amounts_are_not_years(self):
        rows=[]
        for overrides in [dict(REPORT_TYPE='三季报',REPORT_DATE='2026-09-30 00:00:00'),
                          dict(NOTICE_DATE='2999-01-01 00:00:00'),
                          dict(NOTICE_DATE=None),dict(REPORT_DATE='2025-11-30 00:00:00')]:
            r=income()['result']['data'][0];r.update(overrides);rows.append(r)
        self.assertEqual(data._annual(rows,AT),[])

    def test_different_financial_currency_is_not_inferred_from_listing_currency(self):
        raw=income();raw['result']['data'][0]['CURRENCY']='USD'
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw,
            RPT_F10_FINANCE_GCASHFLOW=payload([])),as_of=AT)
        self.assertFalse(result['coverage']['financials'])
        self.assertEqual(result['financials']['reports'],[])
        self.assertTrue(any('原币种' in error for error in result['errors']))

    def test_parent_profit_is_never_substituted_for_total_profit(self):
        raw=income();raw['result']['data'][0].pop('NETPROFIT')
        cash=cashflow();cash['result']['data'][0].pop('NETPROFIT')
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw,
            RPT_F10_FINANCE_GCASHFLOW=cash),as_of=AT)
        report=result['financials']['latest']
        self.assertNotIn('net_income',report)
        self.assertEqual(report['parent_net_income'],35)
        self.assertFalse(report['complete'])
        self.assertEqual(next(a for a in result['source_attempts'] if a.get('dataset')=='income')['status'],'partial')
        self.assertIsNone(stock_financial_review.build(result['financials'],result['company'],as_of=AT)['checks'][0]['value'])

    def test_conflicting_cash_statement_is_atomic_and_keeps_income_evidence(self):
        cash=cashflow();cash['result']['data'][0]['NETPROFIT']=999
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GCASHFLOW=cash),as_of=AT)
        report=result['financials']['latest']
        self.assertEqual(report['net_income'],40)
        self.assertNotIn('operating_cash_flow',report)
        self.assertTrue(any('冲突' in e for e in result['errors']))

    def test_negative_capex_direction_is_not_absed_or_accepted(self):
        raw=cashflow();raw['result']['data'][0]['CONSTRUCT_LONG_ASSET']=-20
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GCASHFLOW=raw),as_of=AT)
        self.assertNotIn('capital_expenditure',result['financials']['latest'])
        self.assertTrue(any('支出方向' in e for e in result['errors']))

    def test_zero_and_negative_cfo_remain_real_values(self):
        for value in (0,-10):
            raw=cashflow();raw['result']['data'][0].update(NETCASH_OPERATE=value,CONSTRUCT_LONG_ASSET=0)
            result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GCASHFLOW=raw),as_of=AT)
            self.assertEqual(result['financials']['latest']['operating_cash_flow'],value)
            self.assertEqual(result['financials']['latest']['capital_expenditure'],0)
            json.dumps(result,allow_nan=False)

    def test_nonfinite_and_boolean_amounts_are_missing_not_zero(self):
        for value in (True,float('nan'),float('inf')):
            raw=income();raw['result']['data'][0]['TOTAL_OPERATE_INCOME']=value
            result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw),as_of=AT)
            self.assertNotIn('revenue',result['financials']['latest'])
            json.dumps(result,allow_nan=False)

    def test_announcements_require_exact_association_safe_id_and_real_notice_date(self):
        raw=notices();base=raw['data']['list'][0]
        raw['data']['list']=[{**base,'codes':[dict(stock_code='600036')]},
                            {**base,'art_code':'../unsafe'},
                            {**base,'notice_date':'2999-01-01 00:00:00'},
                            {**base,'notice_date':'2000-01-01 00:00:00'}]
        self.assertEqual(data._announcements(raw,'600900.SS','600900',AT),[])

    def test_duplicates_are_deduplicated_and_titles_are_plain_text(self):
        raw=notices();raw['data']['list'][0]['title']='<b>公开索引</b>'
        raw['data']['list'].append(copy.deepcopy(raw['data']['list'][0]))
        parsed=data._announcements(raw,'600900.SS','600900',AT)
        self.assertEqual(len(parsed),1);self.assertEqual(parsed[0]['title'],'公开索引')

    def test_failure_is_module_specific_and_does_not_erase_other_sources(self):
        denied=HTTPError('https://example.invalid',403,'Forbidden',{},None)
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=denied),as_of=AT)
        self.assertTrue(result['coverage']['company']);self.assertTrue(result['coverage']['events'])
        attempt=next(a for a in result['source_attempts'] if a.get('dataset')=='income')
        self.assertEqual(attempt['status'],'failed');self.assertIn('403',attempt['error'])
        self.assertNotIn('https://example.invalid',attempt['error'])

    def test_unknown_company_kind_does_not_guess_a_cashflow_endpoint(self):
        raw=profile();raw['result']['data'][0]['ORG_TYPE']='未核类型'
        inc=income();inc['result']['data'][0]['ORG_TYPE']='未核类型'
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_ORG_BASICINFO=raw,
            RPT_F10_FINANCE_GINCOME=inc),as_of=AT)
        self.assertFalse(any('CASHFLOW' in u for u in self.urls))
        self.assertTrue(any(a['status']=='not_supported' for a in result['source_attempts']))

    def test_response_objects_and_inputs_are_read_only(self):
        raw=income();before=copy.deepcopy(raw)
        data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw),as_of=AT)
        self.assertEqual(before,raw)

    def test_metadata_only_and_quarter_only_rows_are_not_financial_coverage(self):
        raw=income();row=raw['result']['data'][0]
        for field in ('TOTAL_OPERATE_INCOME','NETPROFIT','PARENT_NETPROFIT'):row.pop(field)
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw,
            RPT_F10_FINANCE_GCASHFLOW=payload([])),as_of=AT)
        self.assertFalse(result['coverage']['financials'])
        self.assertEqual(result['financials']['reports'],[])
        self.assertTrue(any(a.get('dataset')=='income' and a['status']=='partial' for a in result['source_attempts']))

    def test_empty_announcement_index_is_not_claimed_as_available_news(self):
        result=data.fetch_research('600900.SS','CNY',self.source(events={'success':1,'data':{'list':[]}}),as_of=AT)
        self.assertFalse(result['coverage']['events'])
        self.assertEqual(result['events'],[])
        self.assertEqual(result['source_attempts'][-1]['status'],'partial')

    def test_duplicate_contradictory_annual_rows_do_not_survive_as_one_value(self):
        raw=income();other=copy.deepcopy(raw['result']['data'][0]);other['NETPROFIT']=900;raw['result']['data'].append(other)
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=raw,
            RPT_F10_FINANCE_GCASHFLOW=payload([])),as_of=AT)
        self.assertFalse(result['coverage']['financials'])
        self.assertTrue(any('冲突' in message for message in result['errors']))

    def test_each_field_and_attempt_keep_their_own_published_date(self):
        inc=income();inc['result']['data'][0]['NOTICE_DATE']='2026-05-05 00:00:00'
        result=data.fetch_research('600900.SS','CNY',self.source(RPT_F10_FINANCE_GINCOME=inc),as_of=AT)
        report=result['financials']['latest']
        self.assertEqual(report['field_evidence']['net_income']['published_at'],'2026-05-05')
        self.assertEqual(report['field_evidence']['operating_cash_flow']['published_at'],'2026-04-30')
        cash=next(a for a in result['source_attempts'] if a.get('dataset')=='cashflow')
        self.assertEqual(cash['published_at'],'2026-04-30')

    def test_events_only_never_requests_company_income_or_cashflow(self):
        result=data.fetch_research('600900.SS','CNY',self.source(),as_of=AT,modules=('events',))
        self.assertEqual(len(self.urls),1);self.assertIn('np-anotice-stock',self.urls[0])
        self.assertTrue(result['events']);self.assertEqual(result['company'],{})
        self.assertEqual(result['financials']['reports'],[])
        self.assertEqual(set(result['module_checks']),{'events'})

    def test_financials_only_uses_profile_only_as_statement_type_dependency(self):
        result=data.fetch_research('600900.SS','CNY',self.source(),as_of=AT,modules=('financials',))
        self.assertEqual(len(self.urls),3);self.assertFalse(any('np-anotice-stock' in url for url in self.urls))
        self.assertEqual(result['company'],{});self.assertEqual(result['events'],[])
        self.assertTrue(result['financials']['latest']['complete'])
        self.assertEqual({attempt['module'] for attempt in result['source_attempts']},{'financials'})
        self.assertEqual(set(result['module_checks']),{'financials'})

    def test_scheduled_reuse_retains_undated_profile_and_original_report_evidence(self):
        import stock_research_data
        at=datetime.now(timezone.utc).replace(microsecond=0)
        with patch.object(stock_research_data,'_check_now',return_value=at):
            previous=data.fetch_research('600900.SS','CNY',self.source(),as_of=AT)
        original=copy.deepcopy(previous)
        def forbidden(url):raise AssertionError('deferred source must not be requested')
        with patch.object(stock_research_data,'_check_now',return_value=at+timedelta(hours=23)):
            result=data.fetch_research('600900.SS','CNY',forbidden,as_of=AT,previous=previous,scheduled=True)
        self.assertEqual(result['deferred_modules'],['company','financials','events'])
        self.assertEqual(result['company'],previous['company']);self.assertIsNone(result['company']['as_of'])
        self.assertEqual(result['financials'],previous['financials'])
        self.assertEqual(result['events'],previous['events'])
        self.assertTrue(all(attempt['via']=='cache' for attempt in result['source_attempts']))
        self.assertEqual(result['module_checks'],previous['module_checks'])
        self.assertEqual(previous,original)

    def test_invalid_modules_cannot_reach_the_reader(self):
        for modules in (None,('accounts',),[{}]):
            with self.assertRaises(ValueError):data.fetch_research('600900.SS','CNY',self.source(),as_of=AT,modules=modules)


if __name__=='__main__':unittest.main()
