"""Official issuer JSON contracts; all holdings and weights here are synthetic."""
import copy
from datetime import date
import json
import ssl
import unittest
from unittest.mock import patch

import official_fund_holdings as data


AT = date(2026, 11, 13)


def stock(ticker='AAA', cusip='012345100', weight='90.00%'):
    return dict(securityId=cusip, securityType='EQ.STOCK', securityMainType='EQ',
        securityLongDescription='Synthetic Company '+ticker, ticker=ticker, cusip=cusip,
        marketValuePercentage=weight)


def vanguard():
    return dict(historicalPrice=dict(ticker='VOO'), holdingDetails=dict(asOfDate='09/30/2026',
        equityHoldings=[stock()], shortTermReservesHoldings=[dict(securityId='CASHUSD',
            securityType='CRNY', securityLongDescription='US Dollar', ticker='USD',
            marketValuePercentage='10.00%')], derivativeHoldings=[]))


def invesco(ticker='QQQM'):
    return dict(ticker=ticker, cusip=data.FUNDS[ticker]['cusip'], effectiveBusinessDate='2026-11-12',
        holdings=[dict(issuerName='Synthetic Company', ticker='AAA', cusip='012345100',
            securityTypeName='Common Stock', localCurrencyName='US Dollar',
            percentageOfTotalNetAssets=90, sectorName='Technology'),
            dict(issuerName='US Dollar', ticker='USD', cusip='', securityTypeName='Currency',
            localCurrencyName='US Dollar', percentageOfTotalNetAssets=10)], totalCount=2)


class OfficialFundHoldingsTests(unittest.TestCase):
    def fetch(self, symbol='VOO', payload=None):
        self.urls = []
        value = payload if payload is not None else vanguard()
        def reader(url):
            self.urls.append(url)
            if isinstance(value, Exception): raise value
            return copy.deepcopy(value)
        return data.fetch_snapshot(symbol, reader, as_of=AT)

    def test_official_actual_fund_identity_date_and_stock_cash_are_preserved(self):
        result = self.fetch()
        self.assertEqual(result['symbol'], 'VOO')
        self.assertEqual(result['currency'], 'USD')
        self.assertEqual(result['as_of'], '2026-09-30')
        self.assertTrue(result['official'])
        self.assertTrue(result['complete'])
        self.assertTrue(result['verified_complete_universe'])
        self.assertEqual(result['weight_basis'], 'fund_net_assets')
        self.assertEqual(result['source_url'], data.FUNDS['VOO']['url'])
        self.assertEqual(result['holdings'][0]['weight'], .9)
        self.assertEqual(result['holdings'][0]['issuer_id'], 'CUSIP6:012345')
        self.assertEqual(result['holdings'][1]['kind'], 'cash')
        self.assertIsNone(result['holdings'][1]['symbol'])
        self.assertIsNone(result['holdings'][1]['issuer_id'])
        self.assertAlmostEqual(result['coverage'], .89995)
        self.assertAlmostEqual(result['published_weight_sum'], 1)
        json.dumps(result, allow_nan=False)

    def test_common_share_classes_keep_security_ids_and_share_issuer(self):
        raw = vanguard()
        raw['holdingDetails']['equityHoldings'] = [stock('GOOG', '02079K107', '40.00%'),
                                                  stock('GOOGL', '02079K305', '50.00%')]
        result = self.fetch(payload=raw)
        a, b = result['holdings'][:2]
        self.assertEqual(a['issuer_id'], b['issuer_id'])
        self.assertNotEqual(a['security_id'], b['security_id'])
        self.assertNotEqual(a['symbol'], b['symbol'])

    def test_no_index_basket_or_proxy_is_used_for_missing_actual_fund(self):
        raw = vanguard(); raw['historicalPrice']['ticker'] = 'SPY'
        raw['holdingDetails']['portfolioCompositionFile'] = {'basketId': 'synthetic'}
        result = self.fetch(payload=raw)
        self.assertFalse(result['complete']); self.assertEqual(result['holdings'], [])
        self.assertTrue(any('身份' in e for e in result['errors']))
        raw = vanguard(); raw.pop('holdingDetails')
        raw['benchmarkHoldings'] = [stock(weight='100.00%')]
        self.assertEqual(self.fetch(payload=raw)['holdings'], [])

    def test_invesco_q_actual_fund_route_identity_and_sector_evidence(self):
        for ticker in ('QQQ', 'QQQM'):
            result = self.fetch(ticker, invesco(ticker))
            with self.subTest(ticker=ticker):
                self.assertTrue(result['complete'])
                self.assertEqual(self.urls, [data.FUNDS[ticker]['url']])
                self.assertEqual(result['fund_identity']['cusip'], data.FUNDS[ticker]['cusip'])
                self.assertEqual(result['holdings'][0]['sector'], 'Technology')
                self.assertEqual(result['holdings'][0]['sector_source'], result['source_url'])
                self.assertIsNone(result['holdings'][0]['sector_as_of'])
        for key, value in (('ticker', 'QQQ'), ('cusip', '46090E103')):
            raw = invesco(); raw[key] = value
            result = self.fetch('QQQM', raw)
            self.assertEqual(result['holdings'], [])
            self.assertFalse(result['complete'])

    def test_missing_unrecognized_or_foreign_currency_cannot_become_us_stock(self):
        for currency in (None, 'Euro', 'EUR', 'HK Dollar'):
            raw = invesco(); raw['holdings'][0]['localCurrencyName'] = currency
            with self.subTest(currency=currency):
                row = self.fetch('QQQM', raw)['holdings'][0]
                self.assertIsNone(row['symbol']); self.assertIsNone(row['issuer_id'])
                self.assertIsNone(row['currency'])

    def test_derivative_cash_and_missing_weight_survive_without_stock_identity(self):
        raw = vanguard()
        raw['holdingDetails']['shortTermReservesHoldings'][0]['marketValuePercentage'] = '-0.17%'
        raw['holdingDetails']['derivativeHoldings'] = [dict(securityId='FUTURE', securityType='DE.IND',
            ticker='AAA', securityLongDescription='Synthetic index future', marketValuePercentage='0.03%')]
        raw['holdingDetails']['equityHoldings'].append(dict(securityId='RIGHT', securityType='EQ.RIGHT',
            ticker='AAA', cusip='012345199', securityLongDescription='Synthetic contingent right'))
        result = self.fetch(payload=raw)
        self.assertFalse(result['complete'])
        self.assertFalse(result['normalized'])
        self.assertEqual(len(result['holdings']), 4)
        cash = next(r for r in result['holdings'] if r['kind'] == 'cash')
        self.assertEqual(cash['published_weight'], -.0017)
        self.assertIsNone(cash['weight'])
        for row in result['holdings'][1:]:
            self.assertIsNone(row['symbol']); self.assertIsNone(row['issuer_id'])

    def test_bad_future_or_stale_snapshot_dates_are_not_current_evidence(self):
        for value in (None, 'invalid', '02/30/2026', '11/14/2026'):
            raw = vanguard(); raw['holdingDetails']['asOfDate'] = value
            with self.subTest(value=value):
                result = self.fetch(payload=raw)
                self.assertFalse(result['complete']); self.assertEqual(result['holdings'], [])
        raw = vanguard(); raw['holdingDetails']['asOfDate'] = '01/01/2026'
        result = self.fetch(payload=raw)
        self.assertFalse(result['complete']); self.assertEqual(result['status'], 'stale')
        self.assertTrue(result['errors'])

    def test_published_rounding_is_explicit_and_no_subset_is_scaled_to_hundred(self):
        raw = vanguard(); raw['holdingDetails']['shortTermReservesHoldings'] = []
        raw['holdingDetails']['equityHoldings'] = [stock('AAA', '012345100', '33.33%'),
            stock('BBB', '112345100', '33.33%'), stock('CCC', '212345100', '33.33%')]
        result = self.fetch(payload=raw)
        self.assertTrue(result['complete'])
        self.assertAlmostEqual(result['published_weight_sum'], .9999)
        self.assertAlmostEqual(result['rounding_error_bound'], .00015)
        self.assertAlmostEqual(result['weight_rounding_unit'], .0001)
        self.assertTrue(all(r['weight'] == .3333 for r in result['holdings']))
        self.assertTrue(all(r['weight_error_bound'] == .00005 for r in result['holdings']))
        self.assertFalse(result['normalized']); self.assertIsNone(result['normalization_factor'])
        raw['holdingDetails']['equityHoldings'] = [stock(weight='20.00%')]
        result = self.fetch(payload=raw)
        self.assertFalse(result['complete']); self.assertEqual(result['holdings'][0]['weight'], .2)

    def test_out_of_range_nonfinite_boolean_and_missing_weights_never_become_zero(self):
        for value in ('101.00%', '-1.00%', 'NaN%', 'Infinity%', '1e999%', '1e-999%', True, None):
            raw = vanguard(); raw['holdingDetails']['equityHoldings'][0]['marketValuePercentage'] = value
            with self.subTest(value=value):
                result = self.fetch(payload=raw)
                self.assertFalse(result['complete'])
                self.assertIsNone(result['holdings'][0]['weight'])
                json.dumps(result, allow_nan=False)

    def test_empty_duplicate_and_partial_invesco_pages_are_not_complete(self):
        for changes in ({'holdings': []}, {'hasMore': True}, {'nextPage': 2},
                        {'totalCount': 3}, {'totalCount': True}):
            raw = invesco(); raw.update(changes)
            with self.subTest(changes=changes):
                self.assertFalse(self.fetch('QQQM', raw)['complete'])
        raw = vanguard(); raw['holdingDetails']['equityHoldings'] *= 2
        result = self.fetch(payload=raw)
        self.assertFalse(result['complete']); self.assertEqual(result['holdings'], [])

    def test_unsupported_symbols_network_errors_and_bad_json_keep_unknown(self):
        for symbol in ('SPY', 'VOO?inject=1', 'QQQM.HK', None):
            calls = []
            result = data.fetch_snapshot(symbol, lambda u: calls.append(u), as_of=AT)
            self.assertFalse(result['complete']); self.assertEqual(result['holdings'], [])
            self.assertEqual(calls, [])
        for value in (OSError('offline'), '<html>challenge</html>', {}, []):
            result = self.fetch(payload=value)
            self.assertFalse(result['complete']); self.assertEqual(result['holdings'], [])
            self.assertTrue(result['errors'])

    def test_input_payload_is_read_only_and_us_aliases_are_canonical(self):
        raw = vanguard(); before = copy.deepcopy(raw)
        self.fetch(payload=raw)
        self.assertEqual(raw, before)
        self.assertEqual(self.fetch('US.VOO')['symbol'], 'VOO')
        self.assertEqual(self.fetch('voo.us')['symbol'], 'VOO')

    def test_transport_is_bounded_allowlisted_and_tls_verified(self):
        with patch.object(data, 'urlopen') as opened:
            for url in ('http://investor.vanguard.com/irr/funds/profile/VOO-AdditionalFundData',
                        data.FUNDS['VOO']['url']+'?inject=1', 'https://evil.example.invalid/holdings'):
                with self.assertRaises(ValueError): data._fetch(url)
            opened.assert_not_called()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def geturl(self): return data.FUNDS['VOO']['url']
            def read(self, size):
                self.requested = size
                return b'{}'
        response = Response()
        with patch.object(data, 'urlopen', return_value=response) as opened:
            data._fetch(data.FUNDS['VOO']['url'])
        self.assertEqual(response.requested, data.MAX_BYTES+1)
        self.assertTrue(opened.call_args.kwargs['context'].check_hostname)
        self.assertEqual(opened.call_args.kwargs['context'].verify_mode, ssl.CERT_REQUIRED)

    def test_actual_invesco_response_shape_keeps_offsetting_legs_and_missing_dividend_weight(self):
        # Representative rows from the root's official JSON probe, 2026-11-13.
        # This is a subset fixture, deliberately NOT a complete-weight universe.
        raw = {'cusip': '46138G649', 'effectiveDate': '2026-11-11',
            'effectiveBusinessDate': '2026-11-11', 'totalNumberOfHoldings': 6,
            'holdings': [
                {'ticker': 'AAPL', 'issuerName': 'Apple Inc', 'percentageOfTotalNetAssets': 8.435081,
                 'securityTypeName': 'Common Stock', 'cusip': '037833100', 'currency': 'USD',
                 'localCurrencyName': 'US Dollar', 'securityTypeCode': 'COM'},
                {'ticker': 'ASML', 'issuerName': 'ASML Holding NV', 'percentageOfTotalNetAssets': .647082,
                 'securityTypeName': 'American Depository Receipt - NY', 'cusip': 'N07059210',
                 'currency': 'USD', 'localCurrencyName': 'US Dollar', 'securityTypeCode': 'DRNY'},
                {'ticker': 'NQZ6', 'issuerName': 'CME E-Mini NASDAQ 100 Index Future',
                 'percentageOfTotalNetAssets': .117451, 'securityTypeName': 'Index Future',
                 'cusip': 'NQZ6', 'currency': 'USD', 'localCurrencyName': 'US Dollar', 'securityTypeCode': 'IFUT'},
                {'ticker': None, 'issuerName': 'CONTRA FUTURE FUTURE DEC 18 26',
                 'percentageOfTotalNetAssets': -.117451, 'securityTypeName': 'Synthetic Cash',
                 'cusip': 'NQZ6', 'currency': 'USD', 'localCurrencyName': None, 'securityTypeCode': 'SYN'},
                {'ticker': 'USD', 'issuerName': 'CASH &amp; EQUIVALENTS',
                 'percentageOfTotalNetAssets': 3e-06, 'securityTypeName': 'Currency',
                 'cusip': 'CASHUSD00', 'currency': 'USD', 'localCurrencyName': None, 'securityTypeCode': 'CURR'},
                {'ticker': 'USDPDV', 'issuerName': 'USD Pending Dividends',
                 'percentageOfTotalNetAssets': None, 'securityTypeName': 'Currency',
                 'cusip': None, 'currency': 'USD', 'localCurrencyName': None, 'securityTypeCode': 'CURR'}]}
        result = self.fetch('QQQM', raw)
        self.assertEqual(result['status'], 'available')
        self.assertEqual(len(result['holdings']), 6)
        self.assertFalse(result['complete'])
        self.assertEqual(result['holdings'][1]['symbol'], 'ASML')
        self.assertEqual(result['holdings'][1]['kind'], 'stock')
        self.assertEqual(result['holdings'][2]['kind'], 'derivative')
        self.assertEqual(result['holdings'][3]['published_weight'], -.00117451)
        self.assertIsNone(result['holdings'][3]['weight'])
        self.assertEqual(result['holdings'][4]['weight'], 3e-08)
        self.assertIsNone(result['holdings'][5]['weight'])
        raw['totalNumberOfHoldings'] = 108
        self.assertEqual(self.fetch('QQQM', raw)['status'], 'failed')

    def test_actual_vanguard_reit_classification_is_a_stock_not_cash_or_derivative(self):
        raw = vanguard()
        raw['holdingDetails']['equityHoldings'][0].update(securityType='EQ.REIT',
            securityLongDescription='Welltower Inc', ticker='WELL', cusip='95040Q104', securityId='95040Q104')
        result = self.fetch(payload=raw)
        self.assertEqual(result['holdings'][0]['kind'], 'stock')
        self.assertEqual(result['holdings'][0]['symbol'], 'WELL')


if __name__ == '__main__': unittest.main()
