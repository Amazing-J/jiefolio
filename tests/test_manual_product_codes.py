"""Opaque bank/asset-management codes are identifiers, never public NAVs."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app import Store, sync_quotes, today


class ManualProductCodeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'ledger.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'test','')", (today(),))
            self.aid = self.store.account(db, '合成银行账户', 'CNY')
        self.bank = {'account_id': self.aid, 'name': '合成银行理财A',
            'symbol': '182681043A', 'currency': 'CNY', 'provider': 'manual',
            'quantity': 1, 'price': 12345.67, 'asset_class': 'wealth', 'amount_only': True}

    def tearDown(self):
        self.tmp.cleanup()

    def test_bank_code_and_name_are_distinct_and_value_is_not_a_share_count(self):
        pid = self.store.save_position(self.bank)
        row = next(p for p in self.store.overview()['positions'] if p['id'] == pid)
        self.assertEqual((row['symbol'], row['name']), ('182681043A', '合成银行理财A'))
        self.assertEqual((row['quantity'], row['native_value'], row['provider']), (1, 12345.67, 'manual'))
        self.assertTrue(row['amount_only'])
        self.assertEqual(row['quote_status'], 'amount')

    def test_a_code_does_not_enable_a_market_feed_for_an_amount_product(self):
        pid = self.store.save_position(self.bank)
        fx = {'rates': {'CNY': 7, 'HKD': 7.8}, 'date': today()}
        with patch('app.fetch_json', return_value=fx), \
             patch.object(self.store.integrations, 'prime_stock_quotes') as prime, \
             patch.object(self.store.integrations, 'quote') as quote, \
             patch.object(self.store.tools, 'refresh_market', return_value=[]):
            sync_quotes(self.store)
        quote.assert_not_called()
        prime.assert_called_once_with([])
        row = next(p for p in self.store.overview()['positions'] if p['id'] == pid)
        self.assertEqual((row['native_value'], row['symbol'], row['provider']), (12345.67, '182681043A', 'manual'))

    def test_bank_code_cannot_be_saved_as_a_six_digit_fund_nav(self):
        with self.assertRaisesRegex(ValueError, '公募基金'):
            self.store.save_position({**self.bank, 'provider': 'fund_nav', 'amount_only': False})
        self.assertEqual(self.store.overview()['positions'], [])

    def test_names_cannot_be_saved_in_the_amount_product_code_field(self):
        with self.assertRaisesRegex(ValueError, '名称'):
            self.store.save_position({**self.bank, 'symbol': '这是产品名称A'})
        pid = self.store.save_position({**self.bank, 'symbol': ''})
        self.assertEqual(next(p for p in self.store.overview()['positions'] if p['id'] == pid)['name'], self.bank['name'])


if __name__ == '__main__':
    unittest.main()
