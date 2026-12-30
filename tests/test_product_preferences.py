import tempfile
import unittest
from pathlib import Path

from app import Store


class ProductPreferenceTests(unittest.TestCase):
    def test_market_preference_is_tenant_local_and_preserves_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            first=Store(Path(directory)/'first.sqlite3',seed=False)
            second=Store(Path(directory)/'second.sqlite3',seed=False)
            before=first.overview()
            first.settings({'dividend_market_preference':'CN_A'})
            self.assertEqual(first.overview()['settings']['dividend_market_preference'],'CN_A')
            self.assertNotIn('dividend_market_preference',second.overview()['settings'])
            self.assertEqual(first.overview()['positions'],before['positions'])
            self.assertEqual(first.overview()['ledger'],before['ledger'])
            first.settings({'dividend_market_preference':'HK'})
            self.assertEqual(first.overview()['settings']['dividend_market_preference'],'HK')
            with self.assertRaises(ValueError):
                first.settings({'dividend_market_preference':'unknown'})
            self.assertEqual(first.overview()['settings']['dividend_market_preference'],'HK')
