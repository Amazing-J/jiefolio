"""A complete annual primary report must not suppress typed interim evidence."""
import unittest
from unittest.mock import patch

import stock_research_data
from tests.test_stock_research_data import chart, summary


class InterimSupplementTests(unittest.TestCase):
    def test_complete_primary_annual_still_requests_a_share_interim_periods(self):
        symbol = '600900.SS'
        company = summary(symbol, 'CNY')
        company['quoteSummary']['result'][0]['cashflowStatementHistory']['cashflowStatements'][0]['capitalExpenditures'] = {'raw': -20}
        def source(url):
            if '/chart/' in url:
                return chart(symbol, 'CNY')
            if '/quoteSummary/' in url:
                return company
            return {'news': []}
        supplement = dict(symbol=symbol, currency='CNY', security_type='EQUITY', events=[],
            financials={}, company={}, source_attempts=[], errors=[])
        with patch('a_share_research.fetch_research', return_value=supplement) as alternate:
            result = stock_research_data.fetch_research(symbol, 'CNY', source, alternate_fetcher=lambda _: {})
        self.assertTrue(stock_research_data._complete_annual(result['financials']))
        self.assertIn('financials', alternate.call_args.kwargs['modules'])
        self.assertEqual(result['financials']['reports'][0]['capital_expenditure'], -20)
