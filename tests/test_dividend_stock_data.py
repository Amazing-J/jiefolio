import copy
from datetime import date, datetime, timedelta
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

import dividend_stock_data as data

AS_OF = date(2026, 11, 6)


def stamp(day, currency='USD'):
    return int(datetime.combine(day, datetime.min.time().replace(hour=10), data.research._market_zone(currency)).timestamp())


def chart(symbol='KO', currency='USD', events=None, security_type='EQUITY'):
    rows = []
    day = date(2020, 11, 6)
    while day <= AS_OF:
        if day.weekday() < 5:
            rows.append(day)
        day += timedelta(days=1)
    item = dict(meta=dict(symbol=symbol, currency=currency, instrumentType=security_type,
                          longName='Example company', exchangeTimezoneName=str(data.research._market_zone(currency))),
                timestamp=[stamp(day, currency) for day in rows],
                indicators=dict(adjclose=[dict(adjclose=[50+i*.01 for i in range(len(rows))])],
                                quote=[dict(close=[70+i*.01 for i in range(len(rows))])]))
    if events is not None:
        item['events'] = events
    return {'chart': {'result': [item], 'error': None}}


def annual(symbol='KO', currency='USD'):
    records = []
    for remote, multiplier in [('annualNetIncome', 10), ('annualTotalRevenue', 100),
                                ('annualOperatingCashFlow', 11), ('annualCapitalExpenditure', -1)]:
        records.append(dict(meta=dict(symbol=[symbol], type=[remote]), **{remote: [
            dict(asOfDate=f'{year}-12-31', periodType='12M', currencyCode=currency, reportedValue={'raw': year*multiplier})
            for year in range(2021, 2027)]}))
    return {'timeseries': {'result': records, 'error': None}}


class DividendDataTests(unittest.TestCase):
    def fetch(self, payload=None, reports=None, profile=None, symbol='KO', currency='USD'):
        calls = []
        def source(url):
            calls.append(url)
            self.assertNotIn('quoteSummary', url)
            self.assertNotIn('/search', url)
            return payload if '/chart/' in url and payload is not None else chart(symbol, currency) if '/chart/' in url else reports if reports is not None else annual(symbol, currency)
        result = data.fetch_stock(symbol, currency, source, profile, AS_OF)
        return result, calls

    def test_two_public_requests_completed_history_and_no_event_field_is_covered(self):
        result, calls = self.fetch()
        self.assertEqual(len(calls), 2)
        self.assertTrue(all('period1=' in url and 'period2=' in url for url in calls))
        self.assertTrue(result['dividend_coverage']['complete'])
        self.assertFalse(result['dividend_coverage']['dividend_field_present'])
        self.assertEqual(result['dividends'], [])
        self.assertIn('不保证零分红', result['dividend_coverage']['note'])
        self.assertIsNone(result['quote']['pe_ttm'])
        self.assertIsNone(result['quote']['pb'])
        self.assertIsNone(result['is_reit'])

    def test_three_completed_annual_reports_keep_original_currency_and_no_eps_ratio(self):
        result, _ = self.fetch(reports=annual(currency='CNY'))
        reports = result['financials']['reports']
        self.assertEqual([row['period_end'] for row in reports], ['2025-12-31', '2024-12-31', '2023-12-31'])
        self.assertTrue(all(row['currency']=='CNY' for row in reports))
        self.assertTrue(all(row['period_type']=='annual' for row in reports))
        self.assertNotIn('eps', reports[0])
        self.assertNotIn('payout_ratio', result)

    def test_chart_currency_and_identity_fail_closed(self):
        for payload in (chart('AAPL'), chart(currency='HKD')):
            result, calls = self.fetch(payload=payload)
            self.assertFalse(result['coverage']['history'])
            self.assertFalse(result['dividend_coverage']['complete'])
            self.assertEqual(result['dividends'], [])
            self.assertEqual(len(calls), 2)

    def test_non_equity_returns_classification_without_company_financial_request(self):
        result, calls = self.fetch(payload=chart(security_type='ETF'))
        self.assertEqual(result['security_type'], 'ETF')
        self.assertFalse(result['coverage']['equity'])
        self.assertEqual(result['financials']['reports'], [])
        self.assertEqual(len(calls), 1)

    def test_cached_quote_is_separate_from_completed_raw_ttm_denominator(self):
        profile = dict(symbol='KO', currency='USD', quote_date='2026-11-06', price=100,
                       pe_ttm=20, pb=3, source='富途 OpenAPI', is_reit=False)
        result, _ = self.fetch(profile=profile)
        self.assertEqual(result['quote']['price'], 100)
        self.assertNotEqual(result['history'][-1]['raw_close'], 100)
        self.assertEqual(result['quote']['pe_ttm'], 20)
        self.assertEqual(result['quote']['valuation_as_of'], '2026-11-06')
        self.assertEqual(result['quote']['valuation_source'], '富途 OpenAPI')
        old_valuation, _ = self.fetch(profile={**profile, 'ttm_as_of': '2026-10-30'})
        self.assertEqual(old_valuation['quote']['date'], '2026-11-06')
        self.assertEqual(old_valuation['quote']['valuation_as_of'], '2026-10-30')
        bad = {**profile, 'currency': 'HKD', 'is_reit': True}
        rejected, _ = self.fetch(profile=bad)
        self.assertIsNone(rejected['quote']['pe_ttm'])
        self.assertIsNone(rejected['is_reit'])

    def test_empty_native_cache_is_not_a_currency_mismatch(self):
        result, _ = self.fetch(profile={})
        self.assertEqual(result['errors'], [])
        self.assertIsNotNone(result['quote']['price'])
        self.assertIsNone(result['quote']['pe_ttm'])

    def test_cash_events_remain_unknown_kind_quote_currency_basis_and_ex_dates(self):
        day = date(2025, 5, 5)
        events = dict(dividends={'1': dict(date=stamp(day), amount=.5),
                                 '2': dict(date=stamp(date(2026, 11, 9)), amount=99)})
        result, _ = self.fetch(payload=chart(events=events))
        self.assertEqual(len(result['dividends']), 1)
        event = result['dividends'][0]
        self.assertEqual(event['ex_date'], '2025-05-05')
        self.assertEqual(event['kind'], 'unknown')
        self.assertEqual(event['currency'], 'USD')
        self.assertEqual(event['currency_basis'], 'provider_chart_quote_currency')

    def test_split_blocks_verified_per_share_basis_without_adjusting_cash_amount(self):
        day = date(2025, 5, 5)
        events = dict(dividends={'d': dict(date=stamp(day), amount=.5)},
                      splits={'s': dict(date=stamp(day), numerator=2, denominator=1, splitRatio='2:1')})
        result, _ = self.fetch(payload=chart(events=events))
        self.assertFalse(result['split_basis_verified'])
        self.assertEqual(result['dividends'][0]['amount'], .5)
        self.assertEqual(result['splits'][0]['ratio'], 2)
        self.assertTrue(result['dividend_coverage']['complete'])

    def test_unknown_split_ratio_does_not_erase_cash_event_presence_coverage(self):
        day = date(2025, 5, 5)
        result, _ = self.fetch(payload=chart(events=dict(dividends={'d': dict(date=stamp(day), amount=.5)},
                                                        splits={'s': dict(date=stamp(day))})))
        self.assertTrue(result['dividend_coverage']['complete'])
        self.assertFalse(result['split_basis_verified'])
        self.assertIsNone(result['splits'][0]['ratio'])
        self.assertTrue(result['split_issues'])

    def test_hkd_and_cny_keep_market_identity_and_original_report_currency(self):
        for symbol, currency, market in [('0941.HK', 'HKD', 'HK'), ('600036.SS', 'CNY', 'CN')]:
            with self.subTest(symbol=symbol):
                result, calls = self.fetch(symbol=symbol, currency=currency)
                self.assertEqual(result['market'], market)
                self.assertTrue(result['coverage']['history'])
                self.assertEqual(result['financials']['currency'], currency)
                self.assertEqual(result['quote']['currency'], currency)
                self.assertEqual(len(calls), 2)

    def test_bad_or_conflicting_cash_records_do_not_silently_count_zero(self):
        day = date(2025, 5, 5)
        for event in (dict(date=stamp(day), amount=None), dict(date=stamp(day), amount=float('inf')),
                      dict(date=stamp(day), amount=1, currency='HKD')):
            result, _ = self.fetch(payload=chart(events=dict(dividends={'d': event})))
            self.assertFalse(result['dividend_coverage']['complete'])
            self.assertTrue(result['errors'])

    def test_current_unfinished_bar_and_events_are_not_used(self):
        with patch.object(data.research, '_completed_cutoff', return_value=date(2026, 11, 5)):
            result, _ = self.fetch(payload=chart(events=dict(dividends={'d': dict(date=stamp(AS_OF), amount=1)})))
        self.assertEqual(result['history'][-1]['date'], '2026-11-05')
        self.assertEqual(result['dividends'], [])

    def test_missing_adjusted_history_never_substitutes_unadjusted_closes(self):
        payload = chart();del payload['chart']['result'][0]['indicators']['adjclose']
        result, _ = self.fetch(payload=payload)
        self.assertFalse(result['coverage']['history'])
        self.assertEqual(result['history'], [])

    def test_malformed_event_container_does_not_leave_half_successful_chart(self):
        payload = chart();payload['chart']['result'][0]['events'] = ['malformed']
        result, calls = self.fetch(payload=payload)
        self.assertFalse(result['coverage']['history'])
        self.assertFalse(result['dividend_coverage']['complete'])
        self.assertEqual(result['history'], [])
        self.assertEqual(len(calls), 2)
        self.assertTrue(result['errors'])

    def test_query2_fallback_preserves_diagnostics_and_only_two_named_modules(self):
        calls = []
        def source(url):
            calls.append(url)
            if 'query1.' in url:
                raise OSError('primary unavailable')
            return chart() if '/chart/' in url else annual()
        result = data.fetch_stock('KO', 'USD', source, as_of=AS_OF)
        self.assertEqual(len(calls), 4)
        self.assertTrue(result['coverage']['history'])
        self.assertTrue(result['coverage']['financials'])
        self.assertEqual(len(result['diagnostics']), 2)
        self.assertEqual(result['errors'], [])

    def test_incomplete_listing_history_does_not_claim_five_complete_years(self):
        payload = chart();item = payload['chart']['result'][0]
        start = len(item['timestamp'])-300
        item['timestamp'] = item['timestamp'][start:]
        item['indicators']['adjclose'][0]['adjclose'] = item['indicators']['adjclose'][0]['adjclose'][start:]
        item['indicators']['quote'][0]['close'] = item['indicators']['quote'][0]['close'][start:]
        result, _ = self.fetch(payload=payload)
        self.assertFalse(result['dividend_coverage']['complete'])

    def test_annual_currency_conflicts_remain_separate_and_wrong_symbol_rejected(self):
        payload = annual()
        payload['timeseries']['result'][1]['annualTotalRevenue'][-2]['currencyCode'] = 'CNY'
        result, _ = self.fetch(reports=payload)
        reports = [row for row in result['financials']['reports'] if row['period_end']=='2025-12-31']
        self.assertEqual(len(reports), 2)
        self.assertFalse(any('revenue' in row and 'net_income' in row for row in reports))
        bad, _ = self.fetch(reports=annual('AAPL'))
        self.assertFalse(bad['coverage']['financials'])


if __name__ == '__main__':
    unittest.main()
