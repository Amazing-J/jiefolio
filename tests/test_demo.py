import tempfile
from pathlib import Path
import unittest
import app
import demo


class GoldenPortfolio(unittest.TestCase):
    def test_complete_month_and_current_book(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = demo.build(app, Path(tmp) / "golden.db")
            v = store.overview()
            self.assertAlmostEqual(v["total"], 130000)
            self.assertAlmostEqual(v["exposure_allocation"]["total"], 123000)
            lines = v["steward"]["red_lines"]
            self.assertAlmostEqual(
                lines["investable_total"] - v["steward"]["liabilities"], 118000
            )
            self.assertGreater(lines["summary"]["red"], 0)
            month = app.annual_review.panorama(store, {})["months"][-2]
            parts = month["return_attribution"]
            self.assertEqual(month["net_savings"], 6000)
            for k, v in dict(
                price_return=1300,
                fx_return=500,
                cash_dividends=100,
                realized_interest=150,
                cost_return=-50,
                total_return=2000,
            ).items():
                self.assertAlmostEqual(parts[k + "_cny"], v)
