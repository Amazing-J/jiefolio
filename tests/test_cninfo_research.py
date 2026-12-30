"""Synthetic CNINFO contracts; no account access or live network requests."""
import copy
from datetime import date, datetime, timedelta, timezone
import json
import ssl
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import cninfo_research as data


AT = date(2026, 11, 9)
ORG = 'gssh0600900'


def stamp(day='2026-11-03', hour=0):
    local = datetime.fromisoformat(day).replace(hour=hour, tzinfo=data.TZ)
    return int(local.timestamp()*1000)


def notice(**changes):
    return dict(secCode='600900', orgId=ORG, announcementId='1224875167',
        announcementTitle='合成电力：<em>公开 &amp; 合成</em>公告',
        announcementTime=stamp(), adjunctType='PDF',
        adjunctUrl='finalpage/2026-11-03/1224875167.PDF', **changes)


def payload(rows=None, total=None, more=False, pages=1):
    rows = [notice()] if rows is None else rows
    return dict(announcements=rows, totalAnnouncement=len(rows) if total is None else total,
        totalRecordNum=len(rows) if total is None else total, totalpages=pages, hasMore=more)


class CninfoResearchTests(unittest.TestCase):
    def reader(self, response=None, mapping=None, query=None):
        self.calls = []
        mapping = mapping if mapping is not None else {'stockList': [dict(code='600900', orgId=ORG)]}
        response = response if response is not None else payload()

        def fetch(url, data=None, headers=None):
            self.calls.append(dict(url=url, data=copy.deepcopy(data), headers=headers))
            if url == globals()['data'].MAPPING_URL:
                value = mapping
            elif url == globals()['data'].QUERY_URL:
                value = query(data) if query else response
            else:
                raise AssertionError('unexpected URL: '+url)
            if isinstance(value, Exception):
                raise value
            return copy.deepcopy(value)
        return fetch

    def test_metadata_and_original_link_are_not_content_verification(self):
        result = data.fetch_research('600900.SS', 'CNY', self.reader(), as_of=AT)
        self.assertEqual(result['security_type'], 'EQUITY')
        self.assertTrue(result['coverage']['events'])
        event = result['events'][0]
        self.assertEqual(event['symbol'], '600900.SS')
        self.assertEqual(event['announcement_id'], '1224875167')
        self.assertEqual(event['sec_code'], '600900')
        self.assertEqual(event['org_id'], ORG)
        self.assertEqual(event['date'], '2026-11-03')
        self.assertEqual(event['title'], '合成电力：公开 & 合成公告')
        self.assertEqual(event['kind'], 'announcement')
        self.assertFalse(event['original_verified'])
        self.assertTrue(event['original_link_available'])
        self.assertEqual(event['document_url'], 'https://static.cninfo.com.cn/finalpage/2026-11-03/1224875167.PDF')
        self.assertEqual(urlsplit(event['url']).netloc, 'www.cninfo.com.cn')
        self.assertEqual(urlsplit(event['url']).scheme, 'https')
        self.assertEqual(parse_qs(urlsplit(event['url']).query)['announcementId'], ['1224875167'])
        self.assertIn('待', event['note'])
        self.assertNotIn('dividends', result)
        self.assertNotIn('facts', event)
        attempt = result['source_attempts'][-1]
        self.assertEqual(attempt['module'], 'events')
        self.assertEqual(attempt['status'], 'partial')
        self.assertTrue(attempt['complete'])
        self.assertEqual(attempt['data_as_of'], event['date'])
        self.assertIn(event['document_url'], attempt['evidence_urls'])
        json.dumps(result, allow_nan=False)

    def test_request_uses_real_orgid_and_explicit_ninety_day_window(self):
        data.fetch_research('600900.SS', 'CNY', self.reader(), as_of=AT)
        self.assertEqual(self.calls[0]['url'], data.MAPPING_URL)
        request = self.calls[1]
        self.assertEqual(request['url'], data.QUERY_URL)
        self.assertEqual(request['data']['stock'], '600900,'+ORG)
        start, end = map(date.fromisoformat, request['data']['seDate'].split('~'))
        self.assertEqual(end, AT)
        self.assertGreaterEqual((end-start).days, 90)
        self.assertLessEqual((end-start).days, 366)
        self.assertEqual(int(request['data']['pageNum']), 1)

    def test_only_supported_company_a_shares_make_requests(self):
        for symbol, currency in [('510300.SS', 'CNY'), ('159915.SZ', 'CNY'), ('900901.SS', 'CNY'),
                ('200002.SZ', 'CNY'), ('920001.BJ', 'CNY'), ('000001.SS', 'CNY'),
                ('600900.SZ', 'CNY'), ('600900.SS', 'USD'), ('AAPL', 'USD'),
                ('600900.SS?x=1', 'CNY'), (None, 'CNY')]:
            with self.subTest(symbol=symbol, currency=currency):
                self.assertFalse(data.supports(symbol, currency))
                calls = []
                with self.assertRaises(ValueError):
                    data.fetch_research(symbol, currency, lambda *a, **kw: calls.append(a), as_of=AT)
                self.assertEqual(calls, [])
        for symbol in ('600900.SS', '601318.SS', '688017.SS', '000001.SZ', '300750.SZ'):
            self.assertTrue(data.supports(symbol, 'CNY'))

    def test_missing_failed_or_conflicting_org_mapping_never_guesses_identifier(self):
        for mapping in ({'stockList': [dict(code='601318', orgId='9900002221')]},
                        {'stockList': [dict(code='600900', orgId='../unsafe')]},
                        {'stockList': [dict(code='600900', orgId=ORG), dict(code='600900', orgId='other_org')]},
                        OSError('mapping offline')):
            with self.subTest(mapping=mapping):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(mapping=mapping), as_of=AT)
                self.assertEqual(result['events'], [])
                self.assertEqual(len(self.calls), 1)
                self.assertEqual(result['source_attempts'][-1]['status'], 'failed')
                self.assertTrue(result['errors'])

    def test_every_result_requires_both_exact_security_and_organization_identity(self):
        for changes in ({'secCode': '600036'}, {'orgId': 'wrong_org'}, {'secCode': None}, {'orgId': None}):
            row = notice(); row.update(changes)
            with self.subTest(changes=changes):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([row])), as_of=AT)
                self.assertEqual(result['events'], [])
                self.assertEqual(result['source_attempts'][-1]['status'], 'failed')
                self.assertTrue(any('身份' in error for error in result['errors']))

    def test_publication_milliseconds_are_converted_in_beijing_timezone(self):
        # This is November 2 UTC and November 3 in Beijing.
        raw = notice(); raw['announcementTime'] = int(datetime(2026, 11, 2, 16, 30, tzinfo=timezone.utc).timestamp()*1000)
        result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw])), as_of=AT)
        event = result['events'][0]
        self.assertEqual(event['date'], '2026-11-03')
        self.assertEqual(event['published_at'], '2026-11-03T00:30:00+08:00')

    def test_future_invalid_dates_and_unsafe_announcement_ids_are_rejected(self):
        for changes in ({'announcementTime': stamp('2026-11-10')}, {'announcementTime': True},
                        {'announcementTime': float('nan')}, {'announcementTime': '2026-11-03'},
                        {'announcementId': '../escape'}, {'announcementId': True}):
            raw = notice(); raw.update(changes)
            with self.subTest(changes=changes):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw])), as_of=AT)
                self.assertEqual(result['events'], [])
                self.assertTrue(result['errors'])

    def test_old_rows_do_not_become_recent_and_exact_window_boundary_is_retained(self):
        for days, count in ((90, 1), (91, 0)):
            raw = notice(); raw['announcementTime'] = stamp((AT-timedelta(days=days)).isoformat())
            with self.subTest(days=days):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw])), as_of=AT)
                self.assertEqual(len(result['events']), count)

    def test_only_allowlisted_pdf_paths_become_original_links(self):
        for value in ('https://evil.example.invalid/file.pdf', '//evil.example.invalid/file.pdf', 'javascript:alert(1)',
                      'https://static.cninfo.com.cn.evil.example.invalid/finalpage/2026-11-03/a.pdf',
                      'https' + chr(58) + '//name' + chr(64) + 'static.cninfo.com.cn/finalpage/2026-11-03/a.pdf',
                      'https://static.cninfo.com.cn/finalpage/2026-11-03/a.pdf?redirect=evil',
                      'finalpage/2026-11-03/../escape.pdf', 'finalpage/2026-11-03/a.pdf\n', None):
            raw = notice(); raw['adjunctUrl'] = value
            with self.subTest(value=value):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw])), as_of=AT)
                event = result['events'][0]
                self.assertIsNone(event['document_url'])
                self.assertFalse(event['original_link_available'])
                self.assertFalse(event['original_verified'])

    def test_valid_zero_records_and_network_failure_have_different_statuses(self):
        empty = payload([], total=0); empty['announcements'] = None
        result = data.fetch_research('600900.SS', 'CNY', self.reader(empty), as_of=AT)
        self.assertEqual(result['events'], [])
        self.assertEqual(result['source_attempts'][-1]['status'], 'empty')
        self.assertTrue(result['source_attempts'][-1]['complete'])
        self.assertFalse(result['errors'])
        result = data.fetch_research('600900.SS', 'CNY', self.reader(OSError('offline')), as_of=AT)
        self.assertEqual(result['source_attempts'][-1]['status'], 'failed')
        self.assertFalse(result['source_attempts'][-1]['complete'])
        self.assertTrue(result['errors'])

    def test_multi_page_collection_and_duplicate_consistency(self):
        second = notice(); second['announcementId'] = '1224875168'
        def query(params):
            page = int(params['pageNum'])
            return payload([notice()] if page == 1 else [second], total=2, more=page == 1, pages=2)
        result = data.fetch_research('600900.SS', 'CNY', self.reader(query=query), as_of=AT)
        self.assertEqual(len(result['events']), 2)
        self.assertEqual(result['source_attempts'][-1]['pages'], 2)
        self.assertTrue(result['source_attempts'][-1]['complete'])
        raw = notice()
        result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw, copy.deepcopy(raw)])), as_of=AT)
        self.assertEqual(len(result['events']), 1)
        changed = copy.deepcopy(raw); changed['announcementTitle'] = 'conflicting title'
        result = data.fetch_research('600900.SS', 'CNY', self.reader(payload([raw, changed])), as_of=AT)
        self.assertEqual(result['events'], [])
        self.assertTrue(any('冲突' in error for error in result['errors']))

    def test_pagination_cap_and_later_failure_preserve_explicit_incompleteness(self):
        def query(params):
            raw = notice(); raw['announcementId'] = str(1224875160+int(params['pageNum']))
            return payload([raw], total=10000, more=True, pages=10000)
        result = data.fetch_research('600900.SS', 'CNY', self.reader(query=query), as_of=AT)
        self.assertLessEqual(len(self.calls)-1, data.MAX_PAGES)
        self.assertFalse(result['source_attempts'][-1]['complete'])
        self.assertEqual(result['source_attempts'][-1]['status'], 'partial')
        self.assertTrue(result['errors'])
        def failing_query(params):
            return payload([notice()], total=2, more=True, pages=2) if params['pageNum'] == '1' else OSError('second page failed')
        result = data.fetch_research('600900.SS', 'CNY', self.reader(query=failing_query), as_of=AT)
        self.assertEqual(len(result['events']), 1)
        self.assertEqual(result['source_attempts'][-1]['status'], 'partial')
        self.assertFalse(result['source_attempts'][-1]['complete'])

    def test_contradictory_pagination_never_claims_complete_coverage(self):
        for more, pages in ((False, 1), (None, 2)):
            raw = payload([notice()], total=2, more=more, pages=pages)
            with self.subTest(more=more, pages=pages):
                result = data.fetch_research('600900.SS', 'CNY', self.reader(raw), as_of=AT)
                self.assertFalse(result['source_attempts'][-1]['complete'],
                    'one returned row cannot certify an advertised total of two')
                self.assertTrue(result['errors'])

    def test_response_objects_are_not_mutated(self):
        raw = payload(); before = copy.deepcopy(raw)
        data.fetch_research('600900.SS', 'CNY', self.reader(raw), as_of=AT)
        self.assertEqual(raw, before)

    def test_builtin_transport_rejects_non_allowlisted_routes_and_verifies_tls(self):
        for url in ('http://www.cninfo.com.cn/new/hisAnnouncement/query',
                    'https://evil.example.invalid/new/hisAnnouncement/query', data.QUERY_URL+'?inject=1'):
            with self.subTest(url=url), patch.object(data, 'urlopen') as opened:
                with self.assertRaises(ValueError):
                    data._fetch(url)
                opened.assert_not_called()
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def geturl(self): return data.QUERY_URL
            def read(self, size): return b'{"announcements": [], "totalAnnouncement": 0}'
        with patch.object(data, 'urlopen', return_value=Response()) as opened, patch.object(data.time, 'sleep'):
            data._fetch(data.QUERY_URL, data={'stock': '600900,'+ORG})
        context = opened.call_args.kwargs['context']
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        request = opened.call_args.args[0]
        self.assertEqual(request.get_method(), 'POST')
        self.assertEqual(parse_qs(request.data.decode())['stock'], ['600900,'+ORG])

    def test_transport_rejects_same_host_https_downgrade(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def geturl(self): return data.QUERY_URL.replace('https:', 'http:')
            def read(self, size): return b'{}'
        with patch.object(data, 'urlopen', return_value=Response()), patch.object(data.time, 'sleep'):
            with self.assertRaises(ValueError):
                data._fetch(data.QUERY_URL, data={'stock': '600900,'+ORG})


if __name__ == '__main__':
    unittest.main()
