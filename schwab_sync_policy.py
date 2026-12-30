"""Choose one whole observation for an existing managed Schwab account.

Inputs are internal evidence, never a browser payload. The caller verifies the
exact binding and reconciles the actual rows before setting bound, complete and
reconciled. The cross-source fingerprint covers the economic rows (including
cash) and net value, excluding transport metadata and collection timestamps.

SnapTrade reports separate last-success times for positions and balances.
See https://docs.snaptrade.com/docs/syncing and
https://docs.snaptrade.com/docs/realtime-data. Neither is a quote timestamp.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, localcontext
from hashlib import sha256
import json
from typing import NamedTuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from desktop_observations import finite, observation_time
from refresh_policy import TZ, attempt


# NYSE core cash equities, Eastern time. Include the last 2025 session for rollover.
# https://www.nyse.com/trade/hours-calendars
# https://ir.theice.com/press/news-details/2024/NYSE-Group-Announces-2025-2026-and-2027-Holiday-and-Early-Closings-Calendar/default.aspx
# https://ir.theice.com/press/news-details/2025/NYSE-Group-Announces-2026-2027-and-2028-Holiday-and-Early-Closings-Calendar/default.aspx
# https://ir.theice.com/press/news-details/2026/NYSE-Group-Announces-2027-2028-and-2029-Holiday-and-Early-Closings-Calendar/default.aspx
_NYSE_CLOSED = frozenset("""
2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25
2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18 2027-07-05 2027-09-06 2027-11-25 2027-12-24
2028-01-17 2028-02-21 2028-04-14 2028-05-29 2028-06-19 2028-07-04 2028-09-04 2028-11-23 2028-12-25
2029-01-01 2029-01-15 2029-02-19 2029-03-30 2029-05-28 2029-06-19 2029-07-04 2029-09-03 2029-11-22 2029-12-25
""".split())
_NYSE_EARLY = frozenset("""
2026-11-27 2026-12-24 2027-11-26 2028-07-03 2028-11-24 2029-07-03 2029-11-23 2029-12-24
""".split())


def latest_us_close(now: datetime) -> datetime | None:
    """Latest scheduled NYSE core close through now, in Beijing time.

    Covers 2026–2029 and the final 2025 trading day. This published schedule
    cannot confirm unscheduled halts or establish brokerage data freshness.
    """
    at = _clock(now) if isinstance(now, datetime) else None
    if at is None:
        return None
    try:
        eastern = ZoneInfo('America/New_York')
        day = at.astimezone(eastern).date()
    except (ZoneInfoNotFoundError, OSError, ValueError, OverflowError):
        return None
    if day < date(2025, 12, 31) or day.year > 2029:
        return None
    while day >= date(2025, 12, 30):
        key = day.isoformat()
        if day.weekday() < 5 and key not in _NYSE_CLOSED:
            close = datetime.combine(day, time(13 if key in _NYSE_EARLY else 16), eastern)
            if close <= at:
                return close.astimezone(TZ)
        day -= timedelta(days=1)
    return None


def schwab_sync_route(*, authorized=False, bound=False, reader_available=False):
    """Before any read, dispatch exactly one path for the existing TOS link."""
    if authorized is True and bound is True and reader_available is True:
        return 'snaptrade'
    return 'existing_tos'


def schwab_claim_current(*, expected_link, link, expected_attempt=None, daily_status=None,
                         request_id=None, desktop=None):
    """Compare the captured and locked account_links rows and existing claim.

    The synchronous path uses daily_update_status. Desktop callbacks arrive
    after the daily task may have finished, so check the polled request instead.
    Caller also checks tenant/device authorization and the exact source mapping.
    """
    if (not isinstance(link, dict) or link != expected_link or link.get('provider') != 'tos'
            or link.get('auto_apply') != 1 or not link.get('last_snapshot')
            or not link.get('account_id') or not link.get('external_id')):
        return False
    if desktop is not None or request_id is not None:
        return (expected_attempt is None and daily_status is None and isinstance(desktop, dict)
                and desktop.get('enabled') is True and desktop.get('provider') == 'tos'
                and desktop.get('account_id') == link['account_id']
                and desktop.get('client_account_id') == link['external_id']
                and isinstance(request_id, str) and bool(request_id)
                and request_id == desktop.get('request_id') == desktop.get('polled_request_id')
                and request_id != desktop.get('completed_request_id'))
    if (not isinstance(daily_status, dict) or daily_status != expected_attempt
            or daily_status.get('outcome') != 'running'):
        return False
    count = daily_status.get('attempt_count')
    started = _clock(daily_status.get('attempted_at' if count == 1 else 'retry_attempted_at'))
    return (type(count) is int and count in (1, 2) and started is not None
            and bool(daily_status.get('slot')) and attempt(started, 'quotes') == daily_status['slot'])


class _Evidence(NamedTuple):
    positions: datetime
    balances: datetime
    fingerprint: str

    def covers(self, close):
        return min(self.positions, self.balances) >= close

    def conflicts(self, other):
        # Without a separate digest for each leg, a changed book at an
        # unchanged timestamp cannot be attributed safely.
        return (self.fingerprint != other.fingerprint and
                (self.positions == other.positions or self.balances == other.balances))


def _clock(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value.astimezone(timezone.utc).astimezone(TZ)
    except (ValueError, OverflowError):
        pass
    return None


def schwab_fingerprint(snapshot):
    """Compare already reconciled books across sources, ignoring order and labels."""
    try:
        rows = sorted((r['key'], r['symbol'], r['currency'], r['asset_class'],
                       finite(r['quantity']), finite(r['price']), finite(r.get('cost_basis'), optional=True))
                      for r in snapshot['positions'])
        book = [snapshot['report_currency'], finite(snapshot['reported_total']), rows]
        return sha256(json.dumps(book, allow_nan=False).encode()).hexdigest()
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return None


_MAX_SKEW = timedelta(minutes=5)
_STRICT = Decimal("0.05")


def booked_total(rows):
    """Replay the ledger's numeric USD rows without binary float products."""
    with localcontext() as ctx:
        ctx.prec = 80
        return sum(Decimal(str(finite(row['quantity']))) * Decimal(str(finite(row['price'])))
                   for row in rows)


def valuation_matches(native, net, booked, difference, *, moving=False):
    """Decimal USD. The wider limit is provisional until BOTH books replay."""
    limit = max(Decimal("1"), abs(net) * Decimal("0.01")) if moving else _STRICT
    return (min(native, net) > 0 and abs(booked-native) <= Decimal("0.01")
            and abs(native-net-difference) <= Decimal("0.000000001")
            and max(abs(booked-net), abs(native-net), abs(difference)) <= limit)


def snaptrade_book_matches(snapshot, *, moving=False):
    """Reject a damaged or mixed reader envelope before deriving its digest."""
    try:
        rows = snapshot['positions']
        if not isinstance(rows, list) or len(rows) < 2:
            return False
        keys = set()
        for row in rows:
            symbol, key = row['symbol'], row['key']
            qty, price = finite(row['quantity']), finite(row['price'])
            if (row['currency'] != 'USD' or key in keys or not isinstance(symbol, str)
                    or key != (symbol or 'cash') + ':USD'):
                return False
            if symbol:
                if row['asset_class'] != 'equity' or min(qty, price) <= 0:
                    return False
                if row.get('cost_basis') is not None and finite(row['cost_basis']) < 0:
                    return False
            elif row['asset_class'] != 'cash' or qty != 1 or price < 0:
                return False
            keys.add(key)
        native = Decimal(str(finite(snapshot['broker_valuation_total'])))
        net = Decimal(str(finite(snapshot['reported_total'])))
        booked = booked_total(rows)
        difference = (Decimal(str(finite(snapshot['reconciliation_difference_native'])))
                      if 'reconciliation_difference_native' in snapshot else native-net)
        return 'cash:USD' in keys and valuation_matches(native, net, booked, difference, moving=moving)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


_RECHECKED = object()  # in-process evidence only, never a wire flag or same_batch


def daily_round(result, started_at, current, now):
    """Check one whole read before repeating or comparing. This never authorizes a write."""
    data = snaptrade_evidence(result, bound=True, started_at=started_at, _reviewing=True)
    leg, reason = _evidence(data, 'snaptrade', now, reviewing=True)
    if not leg:
        return None, reason
    close = latest_us_close(now)
    if not close or not leg.covers(close):
        return None, 'before_close' if close else 'unknown_session'
    prior, _ = _evidence(current, current.get('source'), now, applied=True)
    if not prior or leg.conflicts(prior) or leg.positions < prior.positions or leg.balances < prior.balances:
        return None, 'older'
    if started_at > _clock(data['read_at']) or data['same_batch'] is not None:
        return None, 'invalid_time'
    return dict(started_at=data['started_at'], read_at=data['read_at'],
                positions_at=data['positions_at'], balances_at=data['balances_at'],
                scope=result['snapshot']['external_id'], holdings=result['holdings_digest'],
                book=leg.fingerprint, difference=result['reconciliation_difference_native']), None


def marks(snapshot):
    """Amounts needed to replay both books against the unchanged units and cash."""
    return dict(native=snapshot['broker_valuation_total'], net=snapshot['reported_total'],
                prices=[r['price'] for r in snapshot['positions'][:-1]])


def _moving_books(snapshot, first, second):
    a, b = first['marks'], second['marks']
    if (b != marks(snapshot) or not snaptrade_book_matches(snapshot, moving=True)
            or not isinstance(a['prices'], list)
            or len(a['prices']) != len(snapshot['positions'])-1):
        return False
    # The clocks describe separate upstream reads, not individual ticks.
    # Repeated clocks must still agree with the data for that leg.
    if (_clock(first['positions_at']) == _clock(second['positions_at'])
            and (a['prices'] != b['prices'] or a['native'] != b['native'])):
        return False
    if _clock(first['balances_at']) == _clock(second['balances_at']) and a['net'] != b['net']:
        return False
    # Replay the first fingerprint as well as the one we actually book. No
    # changing the cash or quantities to account for the reported NAV gap.
    for record in (first, second):
        values = record['marks']
        rows = [dict(r, price=p) for r, p in zip(snapshot['positions'], values['prices'])]
        rows.append(snapshot['positions'][-1])
        book = dict(snapshot, positions=rows, reported_total=values['net'],
                    broker_valuation_total=values['native'], reconciliation_difference_native=record['difference'])
        if not snaptrade_book_matches(book, moving=True) or schwab_fingerprint(book) != record['book']:
            return False
    return True


def verified_daily(snapshot):
    """Replay a persisted two-read receipt. Neither read implies an atomic batch."""
    try:
        # marks() and _moving_books() vary only the securities before this row.
        rows = snapshot['positions']
        if (not isinstance(rows, list) or len(rows) < 2 or rows[-1]['key'] != 'cash:USD'
                or rows[-1]['asset_class'] != 'cash'):
            return False
        first, second = snapshot['daily_recheck']
        if (first is second or first['holdings'] != second['holdings'] or snapshot['same_batch'] is not None
                or second['book'] != schwab_fingerprint(snapshot)
                or second['difference'] != snapshot['reconciliation_difference_native']
                or second['positions_at'] != snapshot['positions_as_of']
                or second['balances_at'] != snapshot['balances_as_of']):
            return False
        moving = 'marks' in first or 'marks' in second
        if moving:
            if not _moving_books(snapshot, first, second):
                return False
        elif not snaptrade_book_matches(snapshot):
            return False
        previous = None
        for record in (first, second):
            if record['scope'] != snapshot['external_id'] or (not moving and abs(finite(record['difference'])) > .05):
                return False
            for field in ('holdings', 'book'):
                digest = record[field]
                if not isinstance(digest, str) or len(digest) != 64 or not all(c in '0123456789abcdef' for c in digest):
                    return False
            p, b, start, end = (_clock(record[k]) for k in
                                ('positions_at', 'balances_at', 'started_at', 'read_at'))
            close = latest_us_close(end)
            if (not close or start > end or not close <= min(p, b) <= max(p, b) <= end
                    or p.date() != b.date() or abs(p-b) > _MAX_SKEW
                    or (snapshot['effective_freshness'] == 'realtime' and min(p, b) < start)):
                return False
            if previous:
                if (p < previous[0] or b < previous[1] or start < previous[2]
                        or p.date() != previous[0].date() or min(previous[:2]) < close):
                    return False
                # Bound jumps between successive observations of the same
                # endpoint separately from the positions/balances skew.
                if moving and max(p-previous[0], b-previous[1]) > timedelta(seconds=40):
                    return False
            elif p == b and not moving:
                return False
            previous = p, b, end
        return True
    except (TypeError, KeyError, ValueError, OverflowError):
        return False


def snaptrade_evidence(result, *, bound, started_at=None, _reviewing=False):
    """Adapt the trusted read_snapshot result without leaking its account or error.

    bound asserts an independently verified mapping to the existing local link.
    A ready result has passed the reader's completeness and native-value checks.
    Separate upstream clocks must also match the original candidate payload.
    The caller cannot relabel a delayed connection as live or certify a batch
    just because it invoked the reader once.
    """
    rejected = dict(source='snaptrade', bound=bound is True, status='failed')
    if not isinstance(result, dict) or result.get('status') in ('mismatch', 'unbound'):
        return dict(rejected, bound=False)
    snapshot = result.get('snapshot')
    provisional = _reviewing and result.get('status') == 'recheck'
    if ((result.get('status') != 'ready' and not provisional)
            or result.get('error') != '' or result.get('complete') is not True
            or not isinstance(snapshot, dict) or snapshot.get('source') != 'snaptrade'
            or snapshot.get('complete') is not True or snapshot.get('report_currency') != 'USD'):
        return rejected
    for key in ('positions_time_source', 'balances_time_source', 'same_batch', 'data_freshness_mode',
                'effective_freshness', 'report_currency', 'reported_total', 'broker_valuation_total',
                'reconciliation_difference_native'):
        if snapshot.get(key) != result.get(key):
            return rejected
    if (result.get('positions_time_source') != 'AccountInformation_getAllAccountPositions.data_freshness.as_of'
            or result.get('balances_time_source') != 'AccountInformation_getAccountBalancesV2.data_freshness.as_of'):
        return rejected
    freshness = result.get('data_freshness_mode')
    if not isinstance(freshness, dict):
        return rejected
    flags = (freshness.get('institution'), freshness.get('snaptrade'))
    if any(flag not in ('delayed', 'realtime') for flag in flags):
        return rejected
    mode = 'daily' if 'delayed' in flags else 'realtime'
    if result.get('effective_freshness') not in (None, 'delayed' if mode == 'daily' else 'realtime'):
        return rejected
    batch = result.get('same_batch')
    if batch is not None and batch is not True:
        return rejected
    p, b, as_of, read = (_clock(result.get(k)) for k in
                         ('positions_as_of', 'balances_as_of', 'as_of', 'read_at'))
    if (not p or not b or not read or min(p, b) != as_of or max(p, b) > read
            or p != _clock(snapshot.get('positions_as_of'))
            or b != _clock(snapshot.get('balances_as_of')) or as_of != _clock(snapshot.get('as_of'))):
        return rejected
    if provisional and (batch is not None or 'daily_recheck' in snapshot):
        return rejected
    if 'daily_recheck' in snapshot:
        if not verified_daily(snapshot):
            return rejected
    elif not snaptrade_book_matches(snapshot, moving=provisional):
        return rejected
    started = _clock(started_at)
    evidence = dict(source='snaptrade', mode=mode, bound=bound is True, status='ok',
                complete=True, reconciled=True, cash_only=False, fingerprint=schwab_fingerprint(snapshot),
                positions_at=p.isoformat(), balances_at=b.isoformat(), read_at=read.isoformat(),
                same_batch=batch, started_at=started.isoformat() if started else None)
    if 'daily_recheck' in snapshot:
        second = snapshot['daily_recheck'][1]
        if read != _clock(second['read_at']) or (started and
                (started != _clock(second['started_at']) or result.get('holdings_digest') != second['holdings'])):
            return rejected
        evidence['_daily'] = _RECHECKED
    return evidence


def _evidence(data, source, now, *, applied=False, reviewing=False):
    if not isinstance(data, dict) or data.get('source') != source or data.get('bound') is not True:
        return None, 'unbound'
    if data.get('status') != 'ok':
        return None, 'source_error'
    digest = data.get('fingerprint')
    if (data.get('complete') is not True or data.get('reconciled') is not True
            or not isinstance(digest, str) or not digest.strip()
            or type(data.get('cash_only')) is not bool):
        return None, 'unverified'
    if data['cash_only'] and (source != 'tos' or data.get('verified_cash_only') is not True):
        return None, 'unverified_cash_only'
    mode = data.get('mode')
    if source == 'tos' and mode == 'desktop':
        # Local client observation only. Reuse the bridge's upload age limit
        # for incoming observations, never for an already applied baseline.
        observed = _clock(data.get('observed_at'))
        if not observed or observed > now:
            return None, 'invalid_time'
        if not applied:
            try:
                observation_time(observed.isoformat(), now=now)
            except ValueError:
                return None, 'expired_observation'
        return _Evidence(observed, observed, digest), None

    if source != 'snaptrade' or mode not in ('daily', 'realtime'):
        return None, 'unknown_mode'
    positions = _clock(data.get('positions_at'))
    balances = _clock(data.get('balances_at'))
    read = _clock(data.get('read_at', now))
    if not positions or not balances or not read or max(positions, balances) > read or read > now:
        return None, 'invalid_time'
    if positions.date() != balances.date():
        return None, 'cross_day'
    # Matching upstream instants are comparable without asserting atomicity.
    # Differing instants require independent proof even within the local cap.
    same_batch = data.get('same_batch')
    rechecked = reviewing or data.get('_daily') is _RECHECKED
    if ((same_batch is not True and not (same_batch is None and (positions == balances or rechecked)))
            or abs(positions - balances) > _MAX_SKEW):
        return None, 'mixed_batch'
    if mode == 'realtime' and not applied:
        started = _clock(data.get('started_at'))
        if not started or min(positions, balances) < started:
            return None, 'unconfirmed_realtime'
    return _Evidence(positions, balances, digest), None


def _keep(reason):
    return dict(action='keep', source=None, reason=reason)


def decide_schwab_sync(*, now, latest_close, current, snaptrade=None, tos=None,
                       claim_current=False, tos_available=False, tos_pending=False,
                       last_tos_close=None):
    """Return apply, keep or request_tos. No side effects or implicit clock.

    latest_close is the caller's verified latest completed US session close,
    including early closes and holidays. Supply None if unknown. A Beijing
    Saturday may contain Friday's US close. Collection slots cannot supply it.

    Under the existing writer lock the caller must recheck the original claim
    (batch/attempt or desktop request), enabled binding and last_snapshot.
    Only then pass claim_current=True. Persist a request's last_tos_close with
    the existing desktop request atomically, before I/O. On apply, pass just
    the selected original snapshot through the existing guarded apply path.
    """
    if claim_current is not True:
        return _keep('superseded')
    at, close = _clock(now), _clock(latest_close)
    if (not at or not close or close > at or close.astimezone(timezone.utc).weekday() >= 5
            # A Thursday half-day followed by a Friday holiday can span 99 hours.
            or (at - close > timedelta(days=4) and close != latest_us_close(at))):
        return _keep('unknown_session')
    if not isinstance(current, dict) or current.get('source') not in ('tos', 'snaptrade'):
        return _keep('unknown_baseline')
    prior, _ = _evidence(current, current['source'], at, applied=True)
    if not prior:
        return _keep('unknown_baseline')

    primary, reason = _evidence(snaptrade, 'snaptrade', at) if snaptrade is not None else (None, 'no_attempt')
    if snaptrade is not None and reason == 'unbound':
        return _keep(reason)
    backup = None
    backup_error = 'superseded'
    if (tos is not None and tos_available is True
            and (last_tos_close is None or _clock(last_tos_close) == close)):
        backup, backup_error = _evidence(tos, 'tos', at)
    if ((primary and primary.conflicts(prior)) or (backup and backup.conflicts(prior))
            or (primary and backup and primary.conflicts(backup))):
        return _keep('conflict')

    if primary and primary.covers(close):
        if primary.positions < prior.positions or primary.balances < prior.balances:
            return _keep('older')
        if primary == prior:
            return _keep('unchanged')
        return dict(action='apply', source='snaptrade', reason='primary')

    # Do not oscillate or wake the Mac for an already covered session. A
    # later local read alone cannot supersede a successful upstream sync.
    if prior.covers(close):
        return _keep(reason or 'older')
    if tos_available is not True:
        return _keep(reason or 'before_close')
    if tos is not None:
        if not backup:
            return _keep(backup_error)
        # Even a mixed pair can expose a newer leg. An earlier local read is
        # insufficient evidence to replace it, and never supplies missing cash.
        latest = max(prior.positions, prior.balances)
        if snaptrade and snaptrade.get('status') == 'ok':
            for field in ('positions_at', 'balances_at'):
                latest = max(latest, _clock(snaptrade.get(field)) or latest)
        if not backup.covers(close) or backup.positions <= latest:
            return _keep('stale_fallback')
        return dict(action='apply', source='tos', reason='fallback')

    if snaptrade is None:
        return _keep('no_attempt')
    if tos_pending is not False:
        return _keep('tos_pending')
    if last_tos_close is not None:
        previous = _clock(last_tos_close)
        if not previous or previous >= close:
            return _keep('tos_claimed')
    return dict(action='request_tos', source='tos', reason=reason or 'before_close',
                last_tos_close=close.isoformat())
