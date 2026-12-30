"""Public metadata fixtures only; no owner ledger or private broker calls."""
from contextlib import contextmanager
import copy
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import instrument_resolver as resolver


def fund_payload(code='110011', name='易方达优质精选混合(QDII)', typ='QDII-混合偏股'):
    return {'ErrCode': 0, 'Datas': [{'CODE': code, 'NAME': name, 'CATEGORY': 700,
                                  'FundBaseInfo': {'FCODE': code, 'FTYPE': typ, 'JJGS': '测试基金公司'}}]}


class ReadOnlyStore:
    def __init__(self, source='futu'):
        self.source = source
        self.integrations = MagicMock()
        self.integrations.futu.return_value = SimpleNamespace(Market=SimpleNamespace(HK='HK'))
        self.ctx = self.integrations.futu_context.return_value
        self.integrations.futu_rows.side_effect = lambda result: result
        self.ctx.get_stock_basicinfo.return_value = [
            {'code': 'US.VOO', 'name': 'Vanguard S&P 500 ETF', 'stock_type': 'ETF'}]
        self.integrations.quote.return_value = (100.5, '2026-11-06', 'USD', 'test formal quote')

    @contextmanager
    def db(self):
        yield None

    def get_settings(self, db):
        return {'stock_source': self.source}

    def save_position(self, *args, **kwargs):
        raise AssertionError('resolver must not write holdings')


class InstrumentResolverTests(unittest.TestCase):
    def setUp(self):
        resolver._fund_metadata_cache.clear()
        self.clock = patch.object(resolver, 'today', return_value='2026-11-07')
        self.clock.start()
        self.store = ReadOnlyStore()
        self.ctx = self.store.ctx

    def tearDown(self):
        self.clock.stop()
        resolver._fund_metadata_cache.clear()

    def fund(self, payload=None, query='110011', **kwargs):
        self.store.integrations.quote.return_value = (1.2345, '2026-11-05', 'CNY', 'formal unit NAV')
        with patch('app.fetch_json', return_value=payload or fund_payload()):
            return resolver.resolve(self.store, {'kind': 'fund', 'code': query, **kwargs})

    def test_stock_code_identifies_name_market_and_known_index(self):
        result = resolver.resolve(self.store, {'kind': 'stock', 'code': 'VOO'})
        p = result['position']
        self.assertEqual((p['symbol'], p['quote_symbol'], p['currency']), ('VOO', 'VOO', 'USD'))
        self.assertEqual((p['strategy'], p['exposure_group'], p['provider']), ('index', 'sp500', 'yahoo'))
        self.assertEqual((p['price'], p['quote_date'], p['quote_source']), (100.5, '2026-11-06', 'test formal quote'))
        self.assertFalse(result['needs_confirmation'])
        self.ctx.get_stock_basicinfo.assert_called_once_with('HK', code_list=['US.VOO'])
        self.ctx.close.assert_called_once()
        self.assertNotIn('quantity', p)

    def test_hk_code_canonicalizes_without_using_cny_settlement(self):
        self.ctx.get_stock_basicinfo.return_value = [{'code': 'HK.09990', 'name': '星环虚构公司-W', 'stock_type': 'STOCK'}]
        self.store.integrations.quote.return_value = (104.9, '2026-11-06', 'HKD', 'test')
        p = resolver.resolve(self.store, {'kind': 'stock', 'code': '09990'})['position']
        self.assertEqual((p['symbol'], p['currency'], p['exposure_group']), ('9990.HK', 'HKD', 'stocks'))

    def test_numeric_listed_code_uses_metadata_to_resolve_exchange_and_type(self):
        self.ctx.get_stock_basicinfo.return_value = [
            {'code': 'SH.000001', 'name': '上证指数', 'stock_type': 'IDX'},
            {'code': 'SZ.000001', 'name': '平安银行', 'stock_type': 'STOCK'}]
        self.store.integrations.quote.return_value = (10, '2026-11-06', 'CNY', 'test')
        p = resolver.resolve(self.store, {'kind': 'stock', 'code': '000001'})['position']
        self.assertEqual(p['symbol'], '000001.SZ')
        self.ctx.get_stock_basicinfo.assert_called_once_with('HK', code_list=['SH.000001', 'SZ.000001'])

    def test_batch_failure_retries_explicit_candidates_on_same_source_and_resolves_only_valid_exchange(self):
        calls = []
        def query(market, *, code_list):
            calls.append(code_list)
            if len(code_list) > 1 or code_list == ['SZ.600519']:
                raise ValueError('one candidate does not exist')
            return [{'code': 'SH.600519', 'name': '合成股票', 'stock_type': 'STOCK'}]
        self.ctx.get_stock_basicinfo.side_effect = query
        self.store.integrations.quote.return_value = (100, '2026-11-06', 'CNY', 'test')
        with patch('app.fetch_json') as public:
            p = resolver.resolve(self.store, {'kind': 'stock', 'code': '600519'})['position']
        self.assertEqual(p['symbol'], '600519.SS')
        self.assertEqual(calls, [['SH.600519', 'SZ.600519'], ['SH.600519'], ['SZ.600519']])
        self.ctx.close.assert_called_once()
        public.assert_not_called()

    def test_batch_failure_still_rejects_two_existing_exchanges_and_wrong_single_identity(self):
        def query(market, *, code_list):
            if len(code_list) > 1:
                raise ValueError('batch unavailable')
            return [{'code': code_list[0], 'name': '合成证券', 'stock_type': 'STOCK'}]
        self.ctx.get_stock_basicinfo.side_effect = query
        with self.assertRaises(resolver.ResolutionError):
            resolver.resolve(self.store, {'kind': 'stock', 'code': '000001'})
        self.store.integrations.quote.assert_not_called()
        def wrong(market, *, code_list):
            if len(code_list) > 1:
                raise ValueError('batch unavailable')
            return [{'code': 'US.WRONG', 'name': 'Wrong identity', 'stock_type': 'STOCK'}]
        self.ctx.get_stock_basicinfo.side_effect = wrong
        with self.assertRaises(resolver.ResolutionError):
            resolver.resolve(self.store, {'kind': 'stock', 'code': '000001'})
        self.store.integrations.quote.assert_not_called()

    def test_ambiguous_exchange_foreign_identity_and_derivatives_fail(self):
        variants = [
            [{'code': 'SH.000001', 'name': 'A', 'stock_type': 'STOCK'},
             {'code': 'SZ.000001', 'name': 'B', 'stock_type': 'STOCK'}],
            [{'code': 'US.WRONG', 'name': 'Other', 'stock_type': 'STOCK'}],
            [{'code': 'SH.000001', 'name': 'Option', 'stock_type': 'OPTION'}],
        ]
        for rows in variants:
            with self.subTest(rows=rows), self.assertRaises(resolver.ResolutionError):
                self.ctx.get_stock_basicinfo.return_value = rows
                resolver.resolve(self.store, {'kind': 'stock', 'code': '000001'})

    def test_selected_market_must_agree_with_explicit_symbol(self):
        with self.assertRaises(resolver.ResolutionError):
            resolver.resolve(self.store, {'kind': 'stock', 'code': '9990.HK', 'market': 'US'})
        self.ctx.get_stock_basicinfo.assert_not_called()

    def test_no_hidden_metadata_fallback_when_futu_fails(self):
        self.ctx.get_stock_basicinfo.side_effect = OSError('unavailable')
        with patch('app.fetch_json') as public, self.assertRaises(resolver.ResolutionError):
            resolver.resolve(self.store, {'kind': 'stock', 'code': 'VOO'})
        public.assert_not_called()
        self.ctx.close.assert_called_once()

    def test_unknown_etf_does_not_become_a_known_index(self):
        self.ctx.get_stock_basicinfo.return_value = [{'code': 'US.ETFX', 'name': 'Unclassified ETF', 'stock_type': 'ETF'}]
        result = resolver.resolve(self.store, {'kind': 'stock', 'code': 'ETFX'})
        self.assertEqual(result['position']['exposure_group'], 'other')
        self.assertTrue(result['warnings'])

    def test_fund_exact_share_code_preserves_share_name_and_nav_date(self):
        payload = fund_payload('990001', '测试标普500指数(QDII)人民币A', 'QDII-指数')
        result = self.fund(payload, '990001')
        p = result['position']
        self.assertEqual((p['symbol'], p['quote_symbol'], p['currency']), ('990001', '990001', 'CNY'))
        self.assertEqual((p['price'], p['quote_date'], p['provider']), (1.2345, '2026-11-05', 'fund_nav'))
        self.assertEqual((p['exposure_group'], p['strategy']), ('sp500', 'index'))
        self.assertEqual(result['identification']['share_class'], 'A')
        self.assertFalse(result['needs_confirmation'])
        self.assertNotIn('quantity', p)  # Never infer shares from a holding amount.

    def test_complete_fund_name_only_resolves_a_unique_exact_match(self):
        name = '测试纳斯达克100指数(QDII)人民币C'
        result = self.fund(fund_payload('990002', name, 'QDII-指数'), name)
        self.assertEqual(result['position']['symbol'], '990002')
        self.assertEqual(result['identification']['share_class'], 'C')
        resolver._fund_metadata_cache.clear()
        with self.assertRaises(resolver.ResolutionError):
            self.fund(fund_payload('990002', name, 'QDII-指数'), '测试纳斯达克100')

    def test_no_first_candidate_selection_or_wrong_class_substitution(self):
        payload = fund_payload('990001', '同名基金A', '股票型')
        payload['Datas'].append(fund_payload('990002', '同名基金C', '股票型')['Datas'][0])
        with self.assertRaises(resolver.ResolutionError):
            self.fund(payload, '同名基金')
        wrong = fund_payload('990001', '同名基金A', '股票型')
        wrong['Datas'][0]['FundBaseInfo']['FCODE'] = '990002'
        with self.assertRaises(resolver.ResolutionError):
            self.fund(wrong, '990001')

    def test_qdii_unknown_currency_requires_explicit_confirmation(self):
        result = self.fund()
        self.assertTrue(result['needs_confirmation'])
        self.assertEqual(result['identification']['currency_status'], 'requires_user_confirmation')
        self.assertTrue(any('人民币' in x and '美元' in x for x in result['warnings']))

    def test_dollar_fund_share_cannot_use_cny_nav(self):
        with self.assertRaises(resolver.ResolutionError):
            self.fund(fund_payload('990003', '测试标普500指数美元现汇A', 'QDII-指数'), '990003')
        self.store.integrations.quote.assert_not_called()

    def test_money_fund_yields_are_never_misread_as_unit_nav(self):
        payload = fund_payload('990004', '测试货币A', '货币型-普通货币')
        self.store.integrations.quote.return_value = (.48, '2026-11-06', 'CNY', 'daily yield not NAV')
        with self.assertRaises(resolver.ResolutionError):
            self.fund(payload, '990004')
        self.store.integrations.quote.assert_not_called()
        with patch('app.fetch_json', return_value=payload), self.assertRaises(resolver.ResolutionError):
            resolver.assert_unit_nav_fund('990004')

    def test_bond_classification_does_not_guess_long_duration(self):
        result = self.fund(fund_payload('990005', '测试纯债A', '债券型-长债'), '990005')
        self.assertEqual(result['position']['exposure_group'], 'bond')
        self.assertTrue(any('久期' in x for x in result['warnings']))
        result = self.fund(fund_payload('990006', '测试中短债A', '债券型-中短债'), '990006')
        self.assertEqual(result['position']['exposure_group'], 'short_bond')

    def test_stale_future_nonfinite_and_wrong_currency_quotes_cannot_create_positions(self):
        for quote in [(10, '2026-01-01', 'USD', 'test'), (10, '2026-11-08', 'USD', 'test'),
                      (float('nan'), '2026-11-06', 'USD', 'test'),
                      (10, '2026-11-06', 'CNY', 'test')]:
            with self.subTest(quote=quote), self.assertRaises(resolver.ResolutionError):
                self.store.integrations.quote.return_value = quote
                resolver.resolve(self.store, {'kind': 'stock', 'code': 'VOO'})

    def test_public_queries_never_include_account_quantity_cost_or_balances(self):
        self.store.integrations.quote.return_value = (1.2, '2026-11-06', 'CNY', 'NAV')
        with patch('app.fetch_json', return_value=fund_payload()) as fetch:
            resolver.resolve(self.store, {'kind': 'fund', 'code': '110011', 'account_id': 'SECRET_ACCOUNT',
                                         'quantity': 8675309.0, 'cost': 762341.23})
        url = fetch.call_args.args[0]
        self.assertTrue(url.startswith('https://fundsuggest.eastmoney.com/'))
        self.assertNotIn('SECRET_ACCOUNT', url)
        self.assertNotIn('8675309', url)
        self.assertNotIn('762341', url)

    def test_guard_reuses_only_public_identity_cache_and_fails_unknown_types(self):
        with patch('app.fetch_json', return_value=fund_payload()) as fetch:
            one = resolver.assert_unit_nav_fund('110011')
            one['name'] = 'mutated copy'
            two = resolver.assert_unit_nav_fund('110011')
        self.assertNotEqual(two['name'], one['name'])
        self.assertEqual(fetch.call_count, 1)
        resolver._fund_metadata_cache.clear()
        with patch('app.fetch_json', return_value=fund_payload(typ='未知产品')), self.assertRaises(resolver.ResolutionError):
            resolver.assert_unit_nav_fund('110011')

    def test_yahoo_metadata_rejects_mismatched_identity_and_currency(self):
        self.store.source = 'yahoo'
        payload = {'chart': {'result': [{'meta': {'symbol': 'VOO', 'instrumentType': 'ETF',
                                               'longName': 'Vanguard S&P 500 ETF', 'currency': 'USD'}}]}}
        with patch('app.fetch_json', return_value=payload):
            self.assertEqual(resolver.resolve(self.store, {'kind': 'stock', 'code': 'VOO'})['position']['symbol'], 'VOO')
        for field, value in [('symbol', 'WRONG'), ('currency', 'HKD')]:
            other = copy.deepcopy(payload)
            other['chart']['result'][0]['meta'][field] = value
            with patch('app.fetch_json', return_value=other), self.assertRaises(resolver.ResolutionError):
                resolver.resolve(self.store, {'kind': 'stock', 'code': 'VOO'})


if __name__ == '__main__':
    unittest.main()
