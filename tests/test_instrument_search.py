"""Fuzzy product search tests: public fixtures and tenant-local synthetic assets."""
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, today
import instrument_resolver as resolver


def fund(code, name, typ='QDII-指数', **base):
    return {'CODE': code, 'NAME': name, 'CATEGORY': 700,
            'FundBaseInfo': {'FCODE': code, 'FTYPE': typ, 'JJGS': '合成基金管理公司', **base}}


def payload(*rows):
    return {'ErrCode': 0, 'Datas': list(rows)}


class InstrumentSearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / 'assets.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute('INSERT INTO fx VALUES(?,?,?,?,?)', ('CNY', 1, today(), 'test', ''))
            self.aid = self.store.account(db, 'Synthetic private account', 'CNY')
            self.store.put_setting(db, 'stock_source', 'futu')
        resolver._fund_metadata_cache.clear()

    def tearDown(self):
        resolver._fund_metadata_cache.clear()
        self.tmp.cleanup()

    def search(self, data, response=None):
        with patch('app.fetch_json', return_value=response or payload()):
            return resolver.search(self.store, data)

    def amount(self, name='合成固收添益14天持有A', code='182681043A', **kwargs):
        return self.store.save_position({'account_id': self.aid, 'name': name, 'symbol': code,
            'currency': 'CNY', 'provider': 'manual', 'asset_class': 'wealth',
            'quantity': 1, 'price': 123456.78, 'amount_only': True, **kwargs})

    @staticmethod
    def digest(store):
        with store.db() as db:
            return {table: [tuple(r) for r in db.execute('SELECT * FROM ' + table)]
                    for table in ('positions', 'ledger', 'monthly_archives', 'settings')}

    def test_fuzzy_fund_name_returns_distinct_share_candidates_without_selection(self):
        result = self.search({'kind': 'fund', 'query': '标普'}, payload(
            fund('990001', '合成标普500指数(QDII)人民币A'),
            fund('990002', '合成标普500指数(QDII)人民币C')))
        self.assertEqual([x['code'] for x in result['items']], ['990001', '990002'])
        self.assertEqual([x['share_class'] for x in result['items']], ['A', 'C'])
        self.assertTrue(all(x['kind'] == 'fund' and x['valuation_mode'] == 'shares' for x in result['items']))
        self.assertTrue(result['requires_selection'])
        self.assertFalse(result['writes_positions'])
        self.assertNotIn('position', result)

    def test_only_real_fund_category_and_matching_share_code_are_candidates(self):
        valid = fund('990001', '合成标普A')
        invalid = [dict(valid, CATEGORY=100), dict(valid, CODE='NOTAFUND'),
                   fund('990002', '错配基金A', FCODE='990003'),
                   dict(valid, FundBaseInfo=None), fund('990004', None),
                   fund('990005', '类型缺失', FTYPE=None)]
        result = self.search({'kind': 'fund', 'query': '标普'}, payload(valid, *invalid, valid))
        self.assertEqual([x['code'] for x in result['items']], ['990001'])
        self.assertTrue(result['items'][0]['source_url'].startswith('https://fund.eastmoney.com/'))

    def test_bank_style_code_has_amount_hint_without_inventing_bank_identity_or_remote_lookup(self):
        with patch('app.fetch_json') as external, patch.object(self.store.integrations, 'futu_context') as futu:
            result = resolver.search(self.store, {'kind': 'all', 'query': '182681043A'})
        external.assert_not_called()
        futu.assert_not_called()
        self.assertEqual(result['items'], [])
        self.assertEqual(result['entry_hint']['code'], '182681043A')
        self.assertEqual(result['entry_hint']['name'], '')
        self.assertFalse(result['entry_hint']['identity_confirmed'])
        self.assertFalse(result['entry_hint']['auto_nav_supported'])
        self.assertTrue(result['entry_hint']['needs_name'])

    def test_exact_resolve_and_nav_guard_give_compatible_structured_amount_hint(self):
        for call in (lambda: resolver.resolve(self.store, {'kind': 'fund', 'code': '182681043A'}),
                     lambda: resolver.assert_unit_nav_fund('182681043A')):
            with patch('app.fetch_json') as external, self.assertRaises(resolver.ResolutionError) as caught:
                call()
            external.assert_not_called()
            self.assertEqual(caught.exception.entry_hint['kind'], 'amount')
            self.assertIn('6位公募', str(caught.exception))

    def test_local_manual_product_can_be_found_by_name_or_full_code_without_exposing_financial_values(self):
        pid = self.amount()
        for query in ('固收添益', '182681043A'):
            result = self.search({'kind': 'amount', 'query': query})
            self.assertEqual(len(result['items']), 1)
            item = result['items'][0]
            self.assertEqual((item['kind'], item['valuation_mode'], item['code']), ('amount', 'amount', '182681043A'))
            self.assertEqual(item['existing_position_id'], pid)
            text = json.dumps(result, ensure_ascii=False)
            self.assertNotIn('123456.78', text)
            self.assertNotIn(self.aid, text)
            self.assertNotIn('Synthetic private account', text)
            self.assertNotIn('quantity', item)
            self.assertNotIn('price', item)
            self.assertIn('我的已存产品', item['source'])

    def test_private_product_search_stays_in_current_tenant_and_out_of_public_cache(self):
        self.amount(name='PRIVATE_ONLY_固收产品')
        other = Store(self.root / 'other' / 'assets.sqlite3', seed=False)
        with patch('app.fetch_json') as external:
            one = resolver.search(self.store, {'kind': 'amount', 'query': 'PRIVATE_ONLY'})
            two = resolver.search(other, {'kind': 'amount', 'query': 'PRIVATE_ONLY'})
        self.assertEqual(len(one['items']), 1)
        self.assertEqual(two['items'], [])
        external.assert_not_called()
        self.assertFalse(any('PRIVATE_ONLY' in str(x) for x in resolver._fund_metadata_cache.items()))

    def test_manual_share_priced_stock_is_not_misrepresented_as_amount_product(self):
        self.amount(name='合成股数估值', code='STOCKX', quantity=100, price=2,
                    amount_only=False, asset_class='equity')
        self.assertEqual(self.search({'kind': 'amount', 'query': '股数估值'})['items'], [])

    def test_money_fund_and_dollar_share_candidates_offer_amount_mode_not_fake_nav(self):
        result = self.search({'kind': 'fund', 'query': '合成'}, payload(
            fund('990001', '合成货币A', '货币型-普通货币'),
            fund('990002', '合成标普500指数美元现汇A'),
            fund('990003', '合成未知产品A', '未知产品')))
        self.assertTrue(all(x['valuation_mode'] == 'amount' and not x['auto_nav_supported'] for x in result['items']))
        self.assertEqual(result['items'][1]['currency'], 'USD')

    def test_qdii_candidate_currency_is_unknown_until_confirmation(self):
        result = self.search({'kind': 'fund', 'query': '纳斯达克'}, payload(
            fund('990001', '合成纳斯达克100指数(QDII)A')))
        item = result['items'][0]
        self.assertIsNone(item['currency'])
        self.assertTrue(item['currency_confirmation_required'])
        self.assertEqual(item['share_class'], 'A')

    def test_fund_directory_listed_etf_is_routed_to_market_quote_without_guessing_exchange(self):
        response = payload(fund('990001', '合成标普500ETF', '指数型-海外股票'),
                           fund('990002', '合成标普500ETF联接A', '指数型-海外股票'))
        result = self.search({'kind': 'fund', 'query': '标普'}, response)
        listed, feeder = result['items']
        self.assertEqual((listed['kind'], listed['code'], listed['valuation_mode']), ('stock', '990001', 'shares'))
        self.assertTrue(listed['needs_market_verification'])
        self.assertIsNone(listed['currency'])
        self.assertFalse(listed['auto_nav_supported'])
        self.assertEqual(feeder['kind'], 'fund')
        self.assertTrue(feeder['currency_confirmation_required'])
        with patch('app.fetch_json', return_value=response), patch.object(self.store.integrations, 'quote') as quote:
            with self.assertRaises(resolver.ResolutionError):
                resolver.resolve(self.store, {'kind': 'fund', 'code': '990001'})
            with self.assertRaises(resolver.ResolutionError):
                resolver.assert_unit_nav_fund('990001')
        quote.assert_not_called()

    def test_overseas_fund_type_requires_currency_confirmation_without_qdii_in_short_name(self):
        response = payload(fund('990001', '合成标普500指数A', '指数型-海外股票'))
        with patch('app.fetch_json', return_value=response), \
             patch.object(self.store.integrations, 'quote', return_value=(1.5, today(), 'CNY', 'synthetic NAV')):
            result = resolver.resolve(self.store, {'kind': 'fund', 'code': '990001'})
        self.assertTrue(result['needs_confirmation'])
        self.assertEqual(result['identification']['currency_status'], 'requires_user_confirmation')

    def test_short_english_index_keyword_is_not_misread_as_a_bank_product_code(self):
        self.assertIsNone(resolver.amount_entry_hint('SP500ETF'))

    def test_futu_search_uses_verified_market_schema_and_drops_private_watchlist_flag(self):
        rows = [{'market': 'US', 'code': 'VOO', 'name': 'Vanguard S&P 500 ETF', 'sec_type': 'ETF', 'is_watched': True},
                {'market': 'HK', 'code': '00700', 'name': '腾讯控股', 'sec_type': 'STOCK', 'is_watched': False},
                {'market': 'US', 'code': 'OPTION', 'name': '期权', 'sec_type': 'OPTION'},
                {'market': 'JP', 'code': '7203', 'name': 'Unsupported', 'sec_type': 'STOCK'}]
        with patch.object(self.store.integrations, 'futu_context') as context, \
             patch.object(self.store.integrations, 'futu_rows', return_value=rows):
            result = resolver.search(self.store, {'kind': 'stock', 'query': '腾讯'})
        context.return_value.get_search_quote.assert_called_once_with('腾讯', max_count=20)
        context.return_value.close.assert_called_once()
        self.assertEqual([x['code'] for x in result['items']], ['VOO', '0700.HK'])
        self.assertNotIn('is_watched', json.dumps(result))
        self.assertEqual([x['currency'] for x in result['items']], ['USD', 'HKD'])

    def test_futu_search_failure_keeps_fund_results_and_never_falls_back_to_yahoo(self):
        with patch('app.fetch_json', return_value=payload(fund('990001', '合成标普A'))) as fetch, \
             patch.object(self.store.integrations, 'futu_context', side_effect=ValueError('denied')):
            result = resolver.search(self.store, {'kind': 'all', 'query': '标普'})
        self.assertEqual([x['kind'] for x in result['items']], ['fund'])
        self.assertEqual(fetch.call_count, 1)
        self.assertIn('fundsuggest.eastmoney.com', fetch.call_args.args[0])
        self.assertTrue(any('未切换其他' in x for x in result['warnings']))

    def test_new_tenant_cannot_use_owner_opend_for_stock_search(self):
        self.store.allow_local_broker = False
        with patch('connectors.socket.create_connection') as network:
            result = resolver.search(self.store, {'kind': 'stock', 'query': '腾讯'})
        network.assert_not_called()
        self.assertEqual(result['items'], [])
        self.assertTrue(result['warnings'])

    def test_search_has_no_quote_or_ledger_writes_and_sends_only_explicit_query(self):
        self.amount()
        before = self.digest(self.store)
        with patch('app.fetch_json', return_value=payload(fund('990001', '合成标普A'))) as fetch, \
             patch.object(self.store.integrations, 'quote') as quote:
            result = resolver.search(self.store, {'kind': 'fund', 'query': '标普',
                'account_id': self.aid, 'quantity': 98765.4321, 'amount': 123456.78})
        quote.assert_not_called()
        self.assertEqual(self.digest(self.store), before)
        target = fetch.call_args.args[0]
        self.assertNotIn(self.aid, target)
        self.assertNotIn('98765', target)
        self.assertNotIn('123456', target)
        self.assertFalse(result['writes_positions'])

    def test_amount_search_never_queries_external_catalogue(self):
        with patch('app.fetch_json') as external, patch.object(self.store.integrations, 'futu_context') as futu:
            result = resolver.search(self.store, {'kind': 'amount', 'query': '没有的理财名称'})
        external.assert_not_called()
        futu.assert_not_called()
        self.assertEqual(result['items'], [])
        self.assertTrue(any('持有金额' in w for w in result['warnings']))

    def test_exact_resolution_still_rejects_fuzzy_selection(self):
        with patch('app.fetch_json', return_value=payload(
            fund('990001', '合成标普A'), fund('990002', '合成标普C'))), self.assertRaises(resolver.ResolutionError):
            resolver.resolve(self.store, {'kind': 'fund', 'code': '标普'})

    def test_bad_queries_fail_before_remote_requests(self):
        for query in ('', 'A', chr(0)+'bad', 'x' * 81, None):
            with self.subTest(query=query), patch('app.fetch_json') as external, self.assertRaises(resolver.ResolutionError):
                resolver.search(self.store, {'kind': 'fund', 'query': query})
            external.assert_not_called()


if __name__ == '__main__':
    unittest.main()
