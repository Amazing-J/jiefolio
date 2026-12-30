from datetime import date, timedelta
import json
import unittest

import market_sources as sources


AS_OF = date(2026, 11, 9)


def csi(code='000300', name='沪深300', start=date(2020, 11, 9), end=date(2026, 11, 6)):
    rows = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            rows.append(dict(tradeDate=day.strftime('%Y%m%d'), indexCode=code, indexName=name, peg=10+len(rows)/1000))
        day += timedelta(days=1)
    return json.dumps(dict(code='200', success=True, data=rows))


def fetcher(url):
    for code, name in sources.INDEXES:
        if url.startswith(sources.CSI_BASE+'?') and 'indexCode='+code in url:
            return csi(code, name)
    raise AssertionError('unexpected source '+url)


class MarketSourceTests(unittest.TestCase):
    def test_csi_pe_and_three_complete_windows(self):
        result = sources.refresh(fetcher=fetcher, as_of=AS_OF)
        self.assertEqual(len(result['valuations']), 3)
        first = result['valuations'][0]
        self.assertEqual(first['metric'], 'pe')
        self.assertEqual(first['as_of'], '2026-11-06')
        self.assertTrue(all(value['complete'] for value in first['windows'].values()))
        self.assertEqual(first['windows']['5y']['percentile'], 100)
        self.assertTrue(first['hash'])
        self.assertEqual(first['provenance']['field'], 'data[].peg')

    def test_missing_span_never_gets_a_long_window_percentile(self):
        text = csi(start=date(2025, 11, 10))
        result = sources._parse_csi(text, '000300', '沪深300', AS_OF, 'https://example.invalid', 'checked', 'hash')
        self.assertTrue(result['windows']['1y']['complete'])
        self.assertFalse(result['windows']['3y']['complete'])
        self.assertIsNone(result['windows']['3y']['percentile'])
        self.assertIsNone(result['windows']['5y']['percentile'])

    def test_sparse_records_do_not_make_complete_year(self):
        payload = json.loads(csi())
        payload['data'] = payload['data'][::10]
        result = sources._parse_csi(json.dumps(payload), '000300', '沪深300', AS_OF, 'url', 'checked', 'hash')
        self.assertFalse(any(value['complete'] for value in result['windows'].values()))

    def test_total_count_does_not_replace_each_anniversary_year(self):
        payload = json.loads(csi())
        payload['data'] = [row for row in payload['data'] if not '20231106' < row['tradeDate'] <= '20241106'
                           or date.fromisoformat(row['tradeDate'][:4]+'-'+row['tradeDate'][4:6]+'-'+row['tradeDate'][6:]).weekday()==0]
        result = sources._parse_csi(json.dumps(payload), '000300', '沪深300', AS_OF, 'url', 'checked', 'hash')
        self.assertTrue(result['windows']['1y']['complete'])
        self.assertFalse(result['windows']['3y']['complete'])
        self.assertFalse(result['windows']['5y']['complete'])

    def test_bad_values_and_future_rows_are_ignored_without_zero_fill(self):
        payload = json.loads(csi())
        original_count = len(payload['data'])
        payload['data'].extend([dict(tradeDate='29990101', indexName='沪深300', peg=1000),
                                dict(tradeDate='20261107', peg=-1), dict(tradeDate='20261108', peg=float('nan')),
                                dict(tradeDate='20261109', peg=0)])
        result = sources._parse_csi(json.dumps(payload), '000300', '沪深300', AS_OF, 'url', 'checked', 'hash')
        self.assertEqual(result['sample_count'], original_count)
        self.assertEqual(result['discarded_rows'], 4)
        self.assertEqual(result['as_of'], '2026-11-06')

    def test_wrong_identity_and_conflicting_day_rejected(self):
        for edit in ({'indexCode': '000905'}, {'indexName': '中证500'}):
            payload = json.loads(csi())
            payload['data'][0].update(edit)
            with self.subTest(edit=edit), self.assertRaises(ValueError):
                sources._parse_csi(json.dumps(payload), '000300', '沪深300', AS_OF, 'url', 'checked', 'hash')
        payload = json.loads(csi())
        duplicate = dict(payload['data'][-1]);duplicate['peg'] = 999
        payload['data'].append(duplicate)
        with self.assertRaisesRegex(ValueError, '冲突'):
            sources._parse_csi(json.dumps(payload), '000300', '沪深300', AS_OF, 'url', 'checked', 'hash')

    def test_failure_preserves_previous_values_hash_and_original_date(self):
        previous = sources.refresh(fetcher=fetcher, as_of=AS_OF)
        def fail(url):
            raise OSError('source unavailable')
        result = sources.refresh(previous=previous, fetcher=fail, as_of=AS_OF)
        self.assertEqual(result['valuations'][0]['value'], previous['valuations'][0]['value'])
        self.assertEqual(result['valuations'][0]['hash'], previous['valuations'][0]['hash'])
        self.assertEqual(result['valuations'][0]['as_of'], '2026-11-06')
        self.assertTrue(result['valuations'][0]['stale'])

    def test_missing_sources_return_nulls_not_zeroes(self):
        result = sources.refresh(fetcher=lambda _: 'unavailable', as_of=AS_OF)
        self.assertTrue(all(value['value'] is None for value in result['valuations']))

    def test_source_catalog_marks_credentials_without_fake_data(self):
        result = sources.refresh(fetcher=fetcher, as_of=AS_OF)
        by_id = {source['id']: source for source in result['sources']}
        self.assertEqual(by_id['lixinger']['status'], 'requires_credentials')
        self.assertEqual(by_id['danjuan']['status'], 'unavailable')
        self.assertIsNone(by_id['lixinger']['as_of'])
        self.assertIsNone(by_id['danjuan']['hash'])

    def test_zero_external_requests_and_legacy_reference_never_returns(self):
        calls = []
        previous = dict(reference=dict(available=True, market=dict(score=99),
                                       dividend_weather=[dict(score=88)]),
                        source_version='public-market-v2')
        def capture(url):
            calls.append(url)
            return fetcher(url)
        result = sources.refresh(previous=previous, fetcher=capture, as_of=AS_OF)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(url.startswith(sources.CSI_BASE+'?') for url in calls))
        self.assertNotIn('reference', result)
        self.assertNotIn('market', result)
        self.assertNotIn('dividend_weather', result)
        self.assertEqual(result['source_version'], 'public-market-v3')
        self.assertTrue(all(value['provenance']['calculated_by']=='JieFolio' for value in result['valuations']))
        self.assertFalse(any(source['id']=='banma_reference' for source in result['sources']))
        self.assertFalse(hasattr(sources, '_parse_reference'))
        self.assertFalse(hasattr(sources, 'REFERENCE_URL'))

    def test_failed_csi_refresh_only_keeps_own_valuation_cache(self):
        previous = sources.refresh(fetcher=fetcher, as_of=AS_OF)
        previous['reference'] = dict(available=True, market=dict(score=54.5), model_version='external')
        calls = []
        def fail(url):
            calls.append(url)
            raise OSError('source unavailable')
        result = sources.refresh(previous=previous, fetcher=fail, as_of=AS_OF)
        self.assertNotIn('reference', result)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(url.startswith(sources.CSI_BASE+'?') for url in calls))
        self.assertTrue(all(value['stale'] for value in result['valuations']))
        self.assertEqual(result['valuations'][0]['hash'], previous['valuations'][0]['hash'])

    def test_payload_limit_and_future_refresh_are_rejected(self):
        with self.assertRaisesRegex(ValueError, '8MB'):
            sources._read(lambda _: 'x'*(sources.MAX_BYTES+1), 'url')
        with self.assertRaises(ValueError):
            sources.refresh(fetcher=fetcher, as_of='2999-01-01')


if __name__ == '__main__':
    unittest.main()
