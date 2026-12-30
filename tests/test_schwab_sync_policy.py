"""Synthetic observations and published NYSE core session boundaries."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import product
import json
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfoNotFoundError

from refresh_policy import TZ, attempt
from schwab_sync_policy import (decide_schwab_sync, latest_us_close, schwab_claim_current, schwab_fingerprint,
                                schwab_sync_route, snaptrade_book_matches, snaptrade_evidence, valuation_matches)


CLOSE = datetime(2026, 11, 7, 5, tzinfo=TZ)
NOW = CLOSE + timedelta(hours=4, minutes=5)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)


def desktop(at, **changes):
    return dict(dict(source='tos', mode='desktop', status='ok', bound=True, complete=True,
                     reconciled=True, cash_only=False, observed_at=at, fingerprint='desktop'), **changes)


def primary(at, **changes):
    return dict(dict(source='snaptrade', mode='daily', status='ok', bound=True, complete=True,
                     reconciled=True, cash_only=False, positions_at=at, balances_at=at,
                     fingerprint='primary'), **changes)


def decision(**changes):
    params = dict(now=NOW, latest_close=CLOSE, current=desktop(CLOSE - DAY), claim_current=True)
    return decide_schwab_sync(**dict(params, **changes))


def reader_result(positions=CLOSE, balances=CLOSE, read=NOW, freshness='delayed'):
    evidence = dict(positions_as_of=positions.isoformat(), balances_as_of=balances.isoformat(),
                    as_of=min(positions, balances).isoformat(), same_batch=None,
                    positions_time_source='AccountInformation_getAllAccountPositions.data_freshness.as_of',
                    balances_time_source='AccountInformation_getAccountBalancesV2.data_freshness.as_of',
                    data_freshness_mode=dict(institution='realtime', snaptrade=freshness),
                    report_currency='USD', reported_total=110, broker_valuation_total=110, complete=True)
    rows = [dict(key='DEMO:USD', symbol='DEMO', quantity=2, price=50, asset_class='equity', currency='USD'),
            dict(key='cash:USD', symbol='', quantity=1, price=10, asset_class='cash', currency='USD')]
    snapshot = dict(evidence, source='snaptrade', positions=rows)
    return dict(evidence, status='ready', snapshot=snapshot, read_at=read.isoformat(), error='')


class USCloseTests(unittest.TestCase):
    def test_beijing_boundaries_and_timezone_equivalence(self):
        for now, expected in (
            ('2026-01-01 00:00', '2025-12-31 05:00'),  # Dec 31 intraday in New York
            ('2026-01-02 18:00', '2026-01-01 05:00'),
            ('2026-03-10 03:59', '2026-03-07 05:00'),  # spring DST weekend
            ('2026-03-10 04:00', '2026-03-10 04:00'),
            ('2026-11-03 04:59', '2026-10-31 04:00'),  # fall DST weekend
            ('2026-11-03 05:00', '2026-11-03 05:00'),
            ('2026-07-04 08:00', '2026-07-03 04:00'),  # July 3 observed holiday
            ('2027-06-19 08:00', '2027-06-18 04:00'),
            ('2027-12-25 08:00', '2027-12-24 05:00'),
            ('2028-01-03 18:00', '2028-01-01 05:00'),  # Dec 31 was open
            ('2028-04-17 18:00', '2028-04-14 04:00'),  # Good Friday
            ('2029-01-02 18:00', '2028-12-30 05:00'),
            ('2030-01-01 05:00', '2030-01-01 05:00'),  # still 2029 in New York
        ):
            at = datetime.fromisoformat(now).replace(tzinfo=TZ)
            with self.subTest(now=now):
                result = latest_us_close(at)
                self.assertEqual(result, datetime.fromisoformat(expected).replace(tzinfo=TZ))
                self.assertEqual(result.tzinfo, TZ)
                self.assertEqual(result, latest_us_close(at.astimezone(timezone.utc)))

    def test_every_early_close_excludes_future_session_and_after_hours(self):
        for day in ('2026-11-28', '2026-12-25', '2027-11-27', '2028-07-04', '2028-11-25',
                    '2029-07-04', '2029-11-24', '2029-12-25'):
            close = datetime.fromisoformat(day).replace(hour=1 if '-07-' in day else 2, tzinfo=TZ)
            with self.subTest(day=day):
                self.assertLess(latest_us_close(close - SECOND), close)
                self.assertEqual(latest_us_close(close), close)
                self.assertEqual(latest_us_close(close + timedelta(hours=4)), close)

    def test_long_christmas_gap_only_extends_a_verified_close(self):
        at = datetime(2026, 12, 29, 4, 59, 59, tzinfo=TZ)
        close = latest_us_close(at)
        self.assertEqual(close, datetime(2026, 12, 25, 2, tzinfo=TZ))
        params = dict(current=primary(close), snaptrade=primary(close), latest_close=close)
        self.assertEqual(decision(now=at, **params)['reason'], 'unchanged')
        self.assertEqual(decision(now=at + SECOND, **params)['reason'], 'unknown_session')
        self.assertEqual(latest_us_close(at + SECOND), at + SECOND)

    def test_missing_time_zone_calendar_or_unsupported_year_never_guesses(self):
        for at in (None, NOW.isoformat(), NOW.replace(tzinfo=None), datetime(2025, 12, 30, tzinfo=TZ),
                   datetime(2030, 1, 1, 13, tzinfo=TZ), datetime.min.replace(tzinfo=timezone.utc)):
            self.assertIsNone(latest_us_close(at))
        with patch('schwab_sync_policy.ZoneInfo', side_effect=ZoneInfoNotFoundError):
            self.assertIsNone(latest_us_close(NOW))
            self.assertEqual(schwab_sync_route(), 'existing_tos')


class RouteAndClaimTests(unittest.TestCase):
    def setUp(self):
        # Opaque identity sentinels, no account values.
        self.link = dict(provider='tos', account_id=object(), external_id=object(),
                         auto_apply=1, last_snapshot=object())
        self.claim = dict(slot=attempt(NOW, 'quotes'), outcome='running',
                          attempted_at=NOW.isoformat(), attempt_count=1)

    def test_only_ready_reader_replaces_the_original_single_path(self):
        self.assertEqual(schwab_sync_route(), 'existing_tos')
        for a, b, r in product((True, False, None, 1), repeat=3):
            route = schwab_sync_route(authorized=a, bound=b, reader_available=r)
            expected = 'snaptrade' if a is True and b is True and r is True else 'existing_tos'
            self.assertEqual(route, expected)
        self.assertEqual(decision(tos_available=True)['action'], 'keep')

    def test_concurrent_changes_and_late_attempts_cannot_apply_or_wake(self):
        retry = dict(self.claim, attempt_count=2, retry_attempted_at=(NOW + timedelta(hours=1)).isoformat())
        for claim in (self.claim, retry):
            self.assertTrue(schwab_claim_current(expected_link=self.link, link=self.link.copy(),
                                                expected_attempt=claim, daily_status=claim.copy()))
        for link, status in ([(dict(self.link, **delta), self.claim) for delta in (
                dict(auto_apply=0), dict(provider='schwab'), dict(account_id=object()),
                dict(external_id=object()), dict(last_snapshot=object()))] + [
                    (None, self.claim), (self.link, retry), (self.link, dict(self.claim, outcome='success'))]):
            current = schwab_claim_current(expected_link=self.link, link=link,
                                           expected_attempt=self.claim, daily_status=status)
            for snap in (primary(CLOSE), primary(CLOSE, status='timeout')):
                result = decision(snaptrade=snap, tos_available=True, claim_current=current)
                self.assertEqual(result['reason'], 'superseded')
        self.assertEqual(decide_schwab_sync(now=NOW, latest_close=CLOSE, current=desktop(CLOSE),
                                           snaptrade=primary(NOW))['reason'], 'superseded')

    def test_desktop_reply_must_match_polled_unfinished_request_and_original_link(self):
        state = dict(provider='tos', enabled=True, account_id=self.link['account_id'],
                     client_account_id=self.link['external_id'], request_id='current', polled_request_id='current')
        for delta in ({}, dict(enabled=False), dict(polled_request_id='previous'), dict(request_id='later'),
                      dict(completed_request_id='current'), dict(client_account_id=object())):
            actual = schwab_claim_current(expected_link=self.link, link=self.link.copy(),
                                          desktop=dict(state, **delta), request_id='current')
            self.assertEqual(actual, not delta)
        self.assertEqual(decision(tos_available=True, tos=desktop(NOW),
                                  last_tos_close=CLOSE - DAY)['reason'], 'superseded')


class ReaderEvidenceTests(unittest.TestCase):
    def test_tick_limit_is_inclusive_and_requires_independent_recheck(self):
        for net, limit in ((10000, 100), (50, 1)):
            for sign in (1, -1):
                for excess in (Decimal(0), Decimal('0.000000000001')):
                    gap = sign * (limit + excess)
                    native = net + gap
                    with self.subTest(net=net, gap=gap):
                        self.assertEqual(valuation_matches(native, Decimal(net), native, gap, moving=True),
                                         excess == 0)
                        self.assertFalse(valuation_matches(native, Decimal(net), native, gap))

    def test_premarket_recheck_never_authorizes_a_single_book(self):
        for gap, allowed in ((40, True), (-40, True), (250, False), (-250, False)):
            raw = reader_result(NOW - 3 * SECOND, NOW - SECOND)
            book = raw['snapshot']
            book['positions'][0]['price'] = (9990 + gap) / 2
            for obj in (book, raw):
                obj.update(reported_total=10000, broker_valuation_total=10000 + gap,
                           reconciliation_difference_native=gap)
            self.assertEqual(snaptrade_book_matches(book, moving=True), allowed)
            self.assertEqual(snaptrade_evidence(raw, bound=True)['status'], 'failed')
            for key, bad in (('quantity', True), ('price', -1), ('asset_class', 'other'), ('cost_basis', False)):
                with patch.dict(book['positions'][0], {key: bad}):
                    self.assertFalse(snaptrade_book_matches(book, moving=True))

    def test_joint_upstream_time_can_switch_without_fabricating_batch_or_mutating_input(self):
        raw = reader_result()
        original = deepcopy(raw)
        evidence = snaptrade_evidence(raw, bound=True)
        self.assertEqual(evidence['positions_at'], raw['positions_as_of'])
        self.assertEqual(evidence['balances_at'], raw['balances_as_of'])
        self.assertNotEqual(evidence['positions_at'], raw['read_at'])
        self.assertIsNone(evidence['same_batch'])
        self.assertEqual(evidence['mode'], 'daily')
        result = decision(snaptrade=evidence, tos_available=True, tos=desktop(NOW))
        self.assertEqual(result, dict(action='apply', source='snaptrade', reason='primary'))
        self.assertEqual(raw, original)

    def test_two_upstream_clocks_need_independent_proof_even_when_one_second_apart(self):
        raw = reader_result(NOW - 2 * SECOND, NOW - SECOND, freshness='realtime')
        start = NOW - 3 * SECOND
        evidence = snaptrade_evidence(raw, bound=True, started_at=start)
        self.assertEqual(evidence['mode'], 'realtime')
        self.assertEqual(decision(snaptrade=evidence)['reason'], 'mixed_batch')
        self.assertEqual(decision(snaptrade=evidence, tos_available=True, tos=desktop(NOW))['source'], 'tos')
        # Model a hypothetical independent, verified cohort. One reader call
        # alone never supplies this fact, even if its rows reconcile.
        proven = primary(NOW - 2 * SECOND, balances_at=NOW - SECOND, mode='realtime',
                         same_batch=True, started_at=start)
        self.assertEqual(decision(snaptrade=proven)['source'], 'snaptrade')
        for late in (None, NOW - SECOND):
            self.assertEqual(decision(snaptrade=dict(proven, started_at=late))['reason'], 'unconfirmed_realtime')
        self.assertEqual(decision(snaptrade=dict(proven, positions_at=CLOSE))['reason'], 'mixed_batch')

    def test_a_mixed_pair_cannot_be_replaced_by_an_older_or_simultaneous_backup(self):
        raw = reader_result(NOW - 3 * SECOND, NOW - SECOND)
        evidence = snaptrade_evidence(raw, bound=True)
        for at in (NOW - SECOND, NOW - 2 * SECOND):
            actual = decision(snaptrade=evidence, tos_available=True, tos=desktop(at))
            self.assertEqual(actual['reason'], 'stale_fallback')

    def test_delayed_institution_or_connection_cannot_be_promoted_to_live(self):
        for field in ('institution', 'snaptrade'):
            raw = reader_result(freshness='realtime')
            for obj in (raw, raw['snapshot']):
                obj['data_freshness_mode'][field] = 'delayed'
            evidence = snaptrade_evidence(raw, bound=True, started_at=NOW)
            self.assertEqual(evidence['mode'], 'daily')
            self.assertEqual(decision(snaptrade=evidence)['source'], 'snaptrade')

    def test_cross_midnight_uses_absolute_time_for_daily_and_live(self):
        midnight = NOW.replace(hour=0) + DAY
        source = midnight - SECOND
        for mode in ('delayed', 'realtime'):
            raw = reader_result(source.astimezone(timezone.utc), source, midnight, mode)
            evidence = snaptrade_evidence(raw, bound=True, started_at=source - SECOND)
            self.assertEqual(decision(now=midnight, snaptrade=evidence)['source'], 'snaptrade')
            self.assertEqual(decision(now=midnight, current=evidence, snaptrade=evidence,
                                      tos_available=True)['reason'], 'unchanged')

    def test_status_error_omission_false_time_and_envelope_disagreement_keep_book(self):
        for update in (dict(status='unavailable'), dict(status='unbound'), dict(status='read_failed'),
                       dict(status='mismatch'), dict(error='do not echo'), dict(complete=False),
                       dict(snapshot=None), dict(positions_as_of=None), dict(balances_as_of='invalid'),
                       dict(as_of=NOW.isoformat()), dict(read_at=(CLOSE - SECOND).isoformat()),
                       dict(positions_time_source='read_at'), dict(balances_time_source='sync_status')):
            with self.subTest(keys=list(update)):
                evidence = snaptrade_evidence(dict(reader_result(), **update), bound=True)
                result = decision(snaptrade=evidence)
                self.assertEqual(result['action'], 'keep')
                self.assertNotIn('do not echo', str(evidence) + str(result))
        for field in ('positions_as_of', 'balances_as_of', 'as_of', 'reported_total', 'same_batch'):
            raw = reader_result()
            raw['snapshot'][field] = 'changed'
            self.assertEqual(decision(snaptrade=snaptrade_evidence(raw, bound=True))['action'], 'keep')

    def test_unknown_or_contradictory_mode_is_not_realtime(self):
        for flags in (None, {}, dict(institution='unexpected', snaptrade='realtime')):
            raw = reader_result()
            raw['data_freshness_mode'] = raw['snapshot']['data_freshness_mode'] = flags
            self.assertEqual(decision(snaptrade=snaptrade_evidence(raw, bound=True))['action'], 'keep')
        raw = reader_result()
        raw['effective_freshness'] = raw['snapshot']['effective_freshness'] = 'realtime'
        self.assertEqual(decision(snaptrade=snaptrade_evidence(raw, bound=True))['action'], 'keep')

    def test_missing_stock_cash_duplicated_row_and_native_disagreement_fail_closed(self):
        for bad in ('empty', 'no_cash', 'duplicate', 'old_price', 'nan', 'currency', 'net', 'booked'):
            raw = reader_result()
            rows = raw['snapshot']['positions']
            if bad == 'empty':
                rows.pop(0)
            elif bad == 'no_cash':
                rows.pop()
            elif bad == 'duplicate':
                rows.append(rows[0])
            elif bad == 'old_price':
                rows[0]['price'] = 0
            elif bad == 'nan':
                rows[1]['price'] = float('nan')
            elif bad == 'currency':
                rows[1]['currency'] = 'HKD'
            else:
                key = 'reported_total' if bad == 'net' else 'broker_valuation_total'
                raw[key] = raw['snapshot'][key] = 110.051 if bad == 'net' else 110.011
            with self.subTest(bad=bad):
                self.assertEqual(decision(snaptrade=snaptrade_evidence(raw, bound=True))['action'], 'keep')

    def test_fingerprint_ignores_display_and_order_but_includes_cash_cost_and_net(self):
        snapshot = reader_result()['snapshot']
        digest = schwab_fingerprint(snapshot)
        copy = dict(snapshot, source='tos', label='display', positions=list(reversed(snapshot['positions'])))
        self.assertEqual(schwab_fingerprint(copy), digest)
        for field, value in [('cost_basis', 1), ('quantity', 3), ('price', 60)]:
            changed = deepcopy(snapshot)
            changed['positions'][0][field] = value
            self.assertNotEqual(schwab_fingerprint(changed), digest)
        self.assertNotEqual(schwab_fingerprint(dict(snapshot, reported_total=101)), digest)
        copy['positions'][0]['price'] = 11
        self.assertNotEqual(schwab_fingerprint(copy), digest)


class DecisionTests(unittest.TestCase):
    def test_invalid_claim_baseline_or_exact_binding_never_bootstraps_an_account(self):
        for current in (None, {}, desktop(CLOSE, bound=False), desktop(CLOSE, reconciled=False),
                        desktop(CLOSE, observed_at=None), primary(CLOSE, fingerprint='')):
            self.assertEqual(decision(current=current, snaptrade=primary(NOW))['reason'], 'unknown_baseline')
        for flag in (False, None, 1, 'yes'):
            self.assertEqual(decision(snaptrade=primary(NOW, bound=flag), tos_available=True,
                                      tos=desktop(NOW))['reason'], 'unbound')

    def test_separate_watermarks_prevent_hidden_regression_and_overlap(self):
        for side in ('positions_at', 'balances_at'):
            prior = primary(CLOSE, same_batch=True, **{side: CLOSE + 90 * SECOND})
            for offset, reason in ((89, 'older'), (90, 'conflict'), (91, 'primary')):
                incoming = primary(CLOSE + offset * SECOND, fingerprint='changed')
                self.assertEqual(decision(current=prior, snaptrade=incoming)['reason'], reason)
        self.assertEqual(decision(current=primary(CLOSE), snaptrade=primary(CLOSE))['reason'], 'unchanged')
        self.assertEqual(decision(snaptrade=primary(NOW), tos=desktop(NOW),
                                  tos_available=True)['reason'], 'conflict')

    def test_previous_session_does_not_roll_forward_with_attempt_time(self):
        for side in ('positions_at', 'balances_at'):
            incoming = primary(CLOSE + SECOND, read_at=NOW, same_batch=True, **{side: CLOSE - SECOND})
            self.assertEqual(decision(snaptrade=incoming)['reason'], 'before_close')
        for bad in (None, '2026-11-07', NOW.replace(tzinfo=None), NOW + SECOND):
            incoming = primary(CLOSE, positions_at=bad, read_at=NOW, started_at=NOW)
            self.assertEqual(decision(snaptrade=incoming)['reason'], 'invalid_time')
        old = primary(CLOSE - DAY + SECOND, read_at=NOW)
        self.assertEqual(decision(snaptrade=old)['reason'], 'before_close')

    def test_weekend_holiday_season_change_and_expired_session_evidence(self):
        # Supplied hypothetical US closes span a weekend and an offset change.
        for day, hour in ((datetime(2026, 3, 7, tzinfo=TZ), 5), (datetime(2026, 10, 31, tzinfo=TZ), 4)):
            close = day.replace(hour=hour)
            at = close + 2 * DAY + timedelta(hours=13)
            result = decision(now=at, latest_close=close.astimezone(timezone.utc), current=primary(close),
                              snaptrade=primary(close, status='timeout'), tos_available=True)
            self.assertEqual(result['action'], 'keep')
            next_close = (close + 3 * DAY).replace(hour=9 - hour)
            result = decision(now=next_close + SECOND, latest_close=next_close, current=primary(close),
                              snaptrade=primary(next_close))
            self.assertEqual(result['source'], 'snaptrade')
        for close in (None, CLOSE.replace(tzinfo=None), CLOSE - 7 * DAY, NOW + SECOND, NOW.replace(hour=18)):
            self.assertEqual(decision(latest_close=close, snaptrade=primary(CLOSE),
                                      tos_available=True)['reason'], 'unknown_session')
        # An explicitly verified long-weekend close can remain current for four days.
        self.assertEqual(decision(now=CLOSE + 4 * DAY, current=primary(CLOSE), snaptrade=primary(CLOSE),
                                  tos_available=True)['reason'], 'unchanged')
        self.assertEqual(decision(now=CLOSE + 4 * DAY + SECOND, snaptrade=primary(CLOSE))['reason'],
                         'unknown_session')

    def test_ambiguous_liquidation_and_bad_source_need_independent_fallback(self):
        for update in (dict(status='unauthorized'), dict(status='timeout'), dict(status='partial'),
                       dict(complete=False), dict(reconciled=False), dict(mode='unknown'), dict(cash_only=True),
                       dict(cash_only=True, verified_cash_only=True), dict(positions_at=None)):
            incoming = primary(CLOSE, **update)
            self.assertEqual(decision(snaptrade=incoming)['action'], 'keep')
            self.assertEqual(decision(snaptrade=incoming, tos_available=True, tos=desktop(NOW))['source'], 'tos')
        for update in (dict(bound=False), dict(complete=False), dict(reconciled=False), dict(cash_only=True),
                       dict(observed_at=NOW + SECOND), dict(observed_at=NOW - 121 * SECOND)):
            result = decision(snaptrade=primary(CLOSE, status='timeout'), tos_available=True,
                              tos=desktop(NOW, **update))
            self.assertEqual(result['action'], 'keep')
        clear = desktop(NOW, cash_only=True, verified_cash_only=True)
        self.assertEqual(decision(tos=clear, tos_available=True)['source'], 'tos')

    def test_restart_retry_and_second_window_cannot_reissue_a_desktop_request(self):
        failed = primary(CLOSE, status='timeout')
        params = dict(snaptrade=failed, tos_available=True)
        first = decision(**params)
        self.assertEqual(first['action'], 'request_tos')
        persisted = json.loads(json.dumps(first))['last_tos_close']
        for at in (NOW, NOW + timedelta(hours=1), NOW.replace(hour=18), NOW + DAY):
            again = decision(**params, now=at, last_tos_close=persisted)
            self.assertEqual(again['reason'], 'tos_claimed')
        self.assertEqual(decision(**params, tos_pending=True)['reason'], 'tos_pending')
        self.assertEqual(decision(**params, last_tos_close='invalid')['reason'], 'tos_claimed')
        self.assertEqual(decision(**params, last_tos_close=CLOSE - DAY)['action'], 'request_tos')

    def test_recovery_and_later_failure_do_not_oscillate_sources(self):
        prior = desktop(NOW - SECOND)
        fresh = primary(NOW)
        self.assertEqual(decision(current=prior, snaptrade=fresh)['source'], 'snaptrade')
        for incoming in (None, primary(CLOSE), primary(NOW, status='timeout')):
            result = decision(now=NOW + SECOND, current=fresh, snaptrade=incoming,
                              tos=desktop(NOW + SECOND), tos_available=True)
            self.assertEqual(result['action'], 'keep')
        late = decision(current=prior, snaptrade=primary(CLOSE), tos_available=True)
        self.assertEqual(late['reason'], 'older')


if __name__ == '__main__':
    unittest.main()
