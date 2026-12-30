"""Identity, dating and raw-price boundaries for the public Tencent adapter."""
from datetime import date, datetime, timezone, timedelta
import json
import unittest

import tencent_market as market


TZ = timezone(timedelta(hours=8))
AS_OF = date(2026, 11, 10)


def quote_text(code='600519', prefix='sh', price='1500.00', stamp='20261110150003', pe='-12.5', pb=''):
    fields = [''] * 100
    fields[0:6] = ['1', '样例公司', code, price, '1490.00', '1495.00']
    fields[30] = stamp
    fields[33:35] = ['1510.00', '1480.00']
    fields[39], fields[44], fields[45], fields[46] = pe, '10000', '20000', pb
    return 'v_' + prefix + code + '="' + '~'.join(fields) + '";'


def history_text(ticker='sh600519', rows=None, key='day'):
    if rows is None:
        rows = [['2026-11-09', '1490', '1495', '1501', '1480', '100'],
                ['2026-11-10', '1495', '1500', '1510', '1480', '110']]
    return json.dumps(dict(code=0, msg='', data={ticker: {key: rows}}))


def fetcher(quote=None, history=None, calls=None):
    def fetch(url):
        if calls is not None:
            calls.append(url)
        if 'qt.gtimg.cn' in url:
            value = quote_text() if quote is None else quote
        else:
            value = history_text() if history is None else history
        if isinstance(value, Exception):
            raise value
        return value
    return fetch


class TencentMarketTests(unittest.TestCase):
    def test_supported_a_share_codes_and_currency_gate(self):
        for symbol in ('600519.SS', '601398.SS', '603000.SS', '605001.SS', '688981.SS',
                       '689009.SS', '000001.SZ', '001001.SZ', '002001.SZ', '003001.SZ',
                       '300750.SZ', '301001.SZ'):
            with self.subTest(symbol=symbol):
                self.assertTrue(market.supports(symbol, 'CNY'))
        for symbol, currency in [('510300.SS', 'CNY'), ('159919.SZ', 'CNY'),
                                 ('900901.SS', 'CNY'), ('200001.SZ', 'CNY'),
                                 ('920001.BJ', 'CNY'), ('000001.SS', 'CNY'),
                                 ('600519.SZ', 'CNY'), ('600519.SS', 'USD'),
                                 ('ORBT', 'USD'), ('foo600519bar', 'CNY'),
                                 ('6005190', 'CNY'), (None, 'CNY')]:
            with self.subTest(symbol=symbol, currency=currency):
                self.assertFalse(market.supports(symbol, currency))

    def test_quote_keeps_source_day_and_raw_basis(self):
        result = market.fetch_quote('600519.SS', 'CNY', fetcher=fetcher(), as_of=AS_OF)
        self.assertEqual(result['price'], 1500.0)
        self.assertEqual(result['date'], '2026-11-10')
        self.assertTrue(result['source'])
        self.assertTrue(result['source_url'].startswith('https://qt.gtimg.cn/'))
        self.assertTrue(result['fetched_at'])
        self.assertIn('raw', result['price_basis'])

    def test_unsupported_identity_never_requests_public_data(self):
        calls = []
        with self.assertRaises((ValueError, RuntimeError)):
            market.fetch_quote('600519.SZ', 'CNY', fetcher=fetcher(calls=calls), as_of=AS_OF)
        with self.assertRaises((ValueError, RuntimeError)):
            market.fetch_quote('600519.SS', 'USD', fetcher=fetcher(calls=calls), as_of=AS_OF)
        self.assertEqual(calls, [])

    def test_quote_rejects_wrong_identity_and_future_or_invalid_timestamp(self):
        for raw in (quote_text(code='601398'), quote_text(prefix='sz'),
                    quote_text().replace('~600519~', '~601398~'),
                    quote_text(stamp='20261111150003'), quote_text(stamp=''),
                    quote_text(stamp='20261310150003')):
            with self.subTest(raw=raw[:35]), self.assertRaises((ValueError, RuntimeError)):
                market.fetch_quote('600519.SS', 'CNY', fetcher=fetcher(quote=raw), as_of=AS_OF)

    def test_quote_transport_decodes_chinese_gbk_without_changing_identity(self):
        result = market.fetch_quote('600519.SS', 'CNY',
                                     fetcher=fetcher(quote=quote_text().encode('gb18030')), as_of=AS_OF)
        self.assertEqual(result['name'], '样例公司')
        self.assertEqual(result['symbol'], '600519.SS')

    def test_clock_skew_tolerance_cannot_admit_next_calendar_day(self):
        before_midnight = datetime(2026, 11, 10, 23, 59, 30, tzinfo=TZ)
        with self.assertRaises((ValueError, RuntimeError)):
            market.fetch_quote('600519.SS', 'CNY',
                               fetcher=fetcher(quote=quote_text(stamp='20261111000000')),
                               as_of=before_midnight)

    def test_quote_missing_optional_metrics_are_not_zero(self):
        result = market.fetch_quote('600519.SS', 'CNY', fetcher=fetcher(), as_of=AS_OF)
        self.assertEqual(result['pe_ttm'], -12.5)
        self.assertIsNone(result.get('pb'))
        missing = market.fetch_quote('600519.SS', 'CNY',
                                     fetcher=fetcher(quote=quote_text(pe='')), as_of=AS_OF)
        self.assertIsNone(missing.get('pe_ttm'))

    def test_raw_history_is_never_exposed_as_adjusted_total_return(self):
        # A discontinuity such as a split remains raw; the adapter must not invent an adjustment.
        raw = history_text(rows=[['2026-11-09', '100', '100', '101', '99', '100'],
                                 ['2026-11-10', '50', '50', '51', '49', '200']])
        rows = market.fetch_history('600519.SS', 'CNY', fetcher=fetcher(history=raw), as_of=AS_OF)
        self.assertEqual([row['raw_close'] for row in rows], [100.0, 50.0])
        self.assertFalse(any('adjusted_close' in row or 'adjclose' in row for row in rows))

    def test_unfinished_day_is_withheld_until_shanghai_1510(self):
        before = datetime(2026, 11, 10, 15, 9, tzinfo=TZ)
        at_cutoff = datetime(2026, 11, 10, 15, 10, tzinfo=TZ)
        rows = market.fetch_history('600519.SS', 'CNY', fetcher=fetcher(), as_of=before)
        self.assertEqual([row['date'] for row in rows], ['2026-11-09'])
        completed = market.fetch_history('600519.SS', 'CNY', fetcher=fetcher(), as_of=at_cutoff)
        self.assertEqual([row['date'] for row in completed], ['2026-11-09', '2026-11-10'])

    def test_history_rejects_wrong_ticker_duplicates_future_and_adjusted_only(self):
        one = ['2026-11-10', '1495', '1500', '1510', '1480', '110']
        conflict = ['2026-11-10', '1495', '1499', '1510', '1480', '110']
        variants = [history_text(ticker='sh601398'), history_text(rows=[one, one]),
                    history_text(rows=[one, conflict]),
                    history_text(rows=[one, ['2026-11-11', '1', '1', '1', '1', '1']]),
                    history_text(key='qfqday')]
        for raw in variants:
            with self.subTest(raw=raw[:60]), self.assertRaises((ValueError, RuntimeError)):
                market.fetch_history('600519.SS', 'CNY', fetcher=fetcher(history=raw), as_of=AS_OF)

    def test_history_invalid_prices_and_conflicting_ohlc_are_rejected(self):
        for row in (['2026-11-10', '10', '10', '9', '11', '100'],
                    ['2026-11-10', '10', '0', '10', '1', '100'],
                    ['2026-11-10', '10', 'nan', '10', '1', '100'],
                    ['2026-11-10', '10', 'inf', '10', '1', '100'],
                    ['2026-11-10', True, '10', '10', '1', '100']):
            with self.subTest(row=row), self.assertRaises((ValueError, RuntimeError)):
                market.fetch_history('600519.SS', 'CNY',
                                     fetcher=fetcher(history=history_text(rows=[row])), as_of=AS_OF)

    def test_quote_and_history_failures_do_not_discard_the_other_source(self):
        failed_history = market.fetch_market('600519.SS', 'CNY',
                                             fetcher=fetcher(history=OSError('offline')), as_of=AS_OF)
        self.assertEqual(failed_history['quote']['price'], 1500.0)
        self.assertFalse(failed_history['raw_history'])
        self.assertTrue(failed_history['errors'])
        failed_quote = market.fetch_market('600519.SS', 'CNY',
                                           fetcher=fetcher(quote=OSError('offline')), as_of=AS_OF)
        self.assertTrue(failed_quote['raw_history'])
        self.assertFalse(failed_quote['quote'].get('price'))
        self.assertTrue(failed_quote['errors'])

    def test_skip_history_requests_and_attempt_dates_keep_actual_source_day(self):
        calls = []
        result = market.fetch_market('600519.SS', 'CNY', fetcher=fetcher(calls=calls),
                                     as_of=AS_OF, include_history=False)
        self.assertEqual(len(calls), 1)
        self.assertIn('qt.gtimg.cn', calls[0])
        self.assertFalse(result['raw_history'])
        self.assertFalse(any(row.get('module') == 'raw_history' for row in result['source_attempts']))

    def test_provenance_uses_observed_date_instead_of_refresh_date(self):
        raw = history_text(rows=[['2026-11-09', '1490', '1495', '1501', '1480', '100']])
        result = market.fetch_market('600519.SS', 'CNY',
                                     fetcher=fetcher(quote=quote_text(stamp='20261109150003'), history=raw),
                                     as_of=AS_OF)
        self.assertEqual(result['quote']['date'], '2026-11-09')
        self.assertEqual(result['raw_history_meta']['as_of'], '2026-11-09')
        self.assertEqual(result['raw_history_meta']['start'], '2026-11-09')
        self.assertEqual(result['raw_history_meta']['adjustment'], 'raw')
        for attempt in result['source_attempts']:
            self.assertEqual(attempt['data_as_of'], '2026-11-09')
            self.assertEqual(attempt['status'], 'available')
            self.assertTrue(attempt['fetched_at'])


if __name__ == '__main__':
    unittest.main()
