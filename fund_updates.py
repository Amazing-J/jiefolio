"""Low-frequency formal NAV checks, separate from broker/stock synchronization."""
from datetime import datetime
import math

from connectors import TZ, StaleData, error_class, now


def refresh(store, *, status=None):
    """Update only recorded fund NAVs. Never infer or change fund shares."""
    if not store.sync_lock.acquire(blocking=False):
        return None
    results = []
    try:
        from app import fund_quote, valid_nav_date
        with store.db() as db:
            rows = store.integrations.public_quote_rows(db, funds_only=True)
        quotes = {}
        quote_errors = {}
        for row in rows:
            info = dict(id=row['id'], account_id=row['account_id'], provider='fund_nav',
                        affected_position_ids=[row['id']], shares_changed=False)
            try:
                symbol = row['quote_symbol']
                if symbol in quote_errors:
                    raise quote_errors[symbol]
                if symbol not in quotes:
                    try:
                        from instrument_resolver import assert_unit_nav_fund
                        assert_unit_nav_fund(symbol)
                        quotes[symbol] = store.integrations.quote('fund', symbol, fund_quote)
                    except Exception as exc:
                        # One published NAV source attempt per code, including
                        # failures; multiple accounts do not create retries.
                        quote_errors[symbol] = exc
                        raise
                price, dt, currency, source = quotes[symbol]
                if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                    raise ValueError('正式单位净值无效，保留已有值')
                dt = valid_nav_date(dt)
                if currency != row['currency']:
                    raise ValueError('净值币种与持有份额不符，保留已有值')
                if dt < (row['quote_date'] or ''):
                    raise StaleData('净值日期早于现有记录，保留已有值')
                written = store.integrations.write_public_quote(row, quote=(price, dt, currency, source))
                if written:
                    updated = price != row['price'] or dt != row['quote_date']
                    results.append(dict(info, ok=True, date=dt, updated=updated,
                                        outcome='updated' if updated else 'unchanged'))
            except Exception as exc:
                message = str(exc)[:250] if isinstance(exc, ValueError) else '正式净值获取失败，保留已有金额与份额'
                written = store.integrations.write_public_quote(row, error=message)
                if written:
                    results.append(dict(info, ok=False, error=message, error_class=error_class(exc), updated=False))
            if not written:
                results.append(dict(info, ok=None, updated=False, outcome='superseded'))
        with store.db() as db:
            store.put_setting(db, 'fund_nav_last_check', {'checked_at': now(), 'results': results,
                'note': '只采用已公布单位净值；份额变化需同步或补录。净值日期不以检查时间替代。'})
        # Reuse normal daily valuation behavior; never create a confirmed month node.
        if any(row.get('updated') for row in results):
            snapshot = store.capture_after_update()
            if status is not None:
                status.update(snapshot)
        return results
    finally:
        store.sync_lock.release()


def due(store, at=None):
    """Check at most once per 08:30/22:30 slot, persisted across restarts.

    The evening check catches late domestic NAV publication. The next morning
    check catches later QDII disclosures; dates still come from the provider.
    Neither check refreshes stock prices or opens broker sessions.
    """
    import refresh_policy
    at = (at or datetime.now(TZ)).astimezone(TZ)
    attempt = refresh_policy.attempt(at, 'nav')
    if attempt is None or store.sync_lock.locked():
        return False
    with store.db() as db:
        settings = store.get_settings(db)
        if not settings.get('auto_sync') or settings.get('fund_nav_attempt') == attempt:
            return False
        if not store.integrations.public_quote_rows(db, funds_only=True):
            return False
        store.put_setting(db, 'fund_nav_attempt', attempt)
        previous = settings.get('fund_nav_status')
        previous = previous if isinstance(previous, dict) else {}
        status = dict(slot=attempt, last_attempt_at=at.isoformat(timespec='seconds'),
                      last_success_at=previous.get('last_success_at'), outcome='running')
        store.put_setting(db, 'fund_nav_status', status)
    try:
        results = refresh(store, status=status)
        if results is None:
            # Another owner acquired the common sync lock after our pre-check.
            # No external work happened, so leave this window available.
            with store.db() as db:
                store.put_setting(db, 'fund_nav_attempt', settings.get('fund_nav_attempt'))
            status.update(outcome='busy')
        else:
            failed = any(row.get('ok') is not True for row in results)
            status.update(outcome='partial' if failed else 'updated' if any(row.get('updated') for row in results)
                          else 'unchanged' if results else 'empty', finished_at=now(),
                          data_dates=sorted({row['date'] for row in results if isinstance(row.get('date'), str)}))
            if results and not failed:
                status['last_success_at'] = status['finished_at']
    except Exception:
        status.update(outcome='failed', finished_at=now(), error='正式净值后台检查失败，保留已有净值、日期和份额。')
    with store.db() as db:
        store.put_setting(db, 'fund_nav_status', status)
    return True
