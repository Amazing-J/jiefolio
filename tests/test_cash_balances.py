"""Cash flows must change money values for either historic storage layout."""
import tempfile
import unittest
from pathlib import Path

from app import Store, today


class CashBalanceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'assets.sqlite3', seed=False)
        with self.store.db() as db:
            db.execute("INSERT INTO fx VALUES('CNY',1,?,'test','')", (today(),))
            self.aid = self.store.account(db, '现金账户', 'CNY')
            self.bid = self.store.account(db, '收款账户', 'CNY')

    def tearDown(self):
        self.tmp.cleanup()

    def cash(self, amount, account=None, legacy=False):
        return self.store.save_position({'account_id': account or self.aid, 'name': '现金余额',
            'currency': 'CNY', 'asset_class': 'cash', 'provider': 'manual',
            'quantity': amount if legacy else 1, 'price': 1 if legacy else amount,
            'amount_only': not legacy})

    def value(self, pid):
        with self.store.db() as db:
            row = db.execute('SELECT quantity,price FROM positions WHERE id=?', (pid,)).fetchone()
            return row[0] * row[1]

    def flow(self, kind, amount, **more):
        return self.store.transaction({'kind': kind, 'amount': amount, 'date': today(),
            'account_id': self.aid, 'currency': 'CNY', **more})

    def test_salary_and_expense_do_not_multiply_amount_mode_balance(self):
        cash = self.cash(1000)
        self.store.capture()
        before = self.store.overview()['total']
        self.flow('income', 90000)
        self.assertEqual(self.value(cash), 91000)
        self.assertEqual(self.store.overview()['total'] - before, 90000)
        self.assertAlmostEqual(self.store.overview()['performance']['estimated_profit'], 0)
        self.flow('expense', 4000)
        self.assertEqual(self.value(cash), 87000)
        self.assertAlmostEqual(self.store.overview()['performance']['estimated_profit'], 0)
        self.assertTrue(next(p for p in self.store.overview()['positions'] if p['id'] == cash)['amount_only'])

    def test_transfer_conserves_assets_for_mixed_cash_layouts(self):
        source = self.cash(10000)
        target = self.cash(500, self.bid, legacy=True)
        before = self.store.overview()['total']
        self.flow('transfer', 3000, target_account_id=self.bid)
        self.assertEqual((self.value(source), self.value(target)), (7000, 3500))
        self.assertEqual(self.store.overview()['total'], before)

    def test_buy_sell_and_dividend_use_cash_value(self):
        cash = self.cash(1000)
        stock = self.store.save_position({'account_id': self.aid, 'name': '测试股票',
            'currency': 'CNY', 'quantity': 2, 'price': 100, 'asset_class': 'equity'})
        before = self.store.overview()['total']
        self.flow('buy', 200, position_id=stock, quantity=2, price=100)
        self.assertEqual(self.value(cash), 800)
        self.assertEqual(self.store.overview()['total'], before)
        self.flow('sell', 100, position_id=stock, quantity=1, price=100)
        self.assertEqual(self.value(cash), 900)
        self.assertEqual(self.store.overview()['total'], before)
        self.flow('dividend', 10)
        self.assertEqual(self.value(cash), 910)
        self.assertEqual(self.store.overview()['total'], before + 10)

    def test_insufficient_money_rolls_back_without_touching_balance(self):
        cash = self.cash(1000)
        with self.store.db() as db:
            before = [tuple(r) for r in db.execute('SELECT * FROM ledger')]
        with self.assertRaises(ValueError):
            self.flow('expense', 1000.01)
        self.assertEqual(self.value(cash), 1000)
        with self.store.db() as db:
            self.assertEqual([tuple(r) for r in db.execute('SELECT * FROM ledger')], before)


if __name__ == '__main__':
    unittest.main()
