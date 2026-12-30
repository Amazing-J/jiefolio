"""Exchange-local equity sessions. Early closes count as sessions.

CN and HK dates for 2028-29 are provisional holiday projections. Replace
them when the exchanges publish their annual closures. A date beyond the
table uses weekdays with a warning, never a permanent quote outage.
"""
from datetime import date, datetime, timedelta
import logging
from zoneinfo import ZoneInfo

START = date(2025, 1, 1)
END = date(2029, 12, 31)
ZONES = {"CN": "Asia/Shanghai", "HK": "Asia/Hong_Kong", "US": "America/New_York"}
_ALIASES = {"CN_SH": "CN", "CN_SZ": "CN", "CNY": "CN", "HKD": "HK", "USD": "US"}
MAX_SESSIONS = 2

# Shanghai/Shenzhen weekday closures. Do not reinterpret signed broker receipts.
# https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20241223_10767110.shtml
# https://www.sse.com.cn/disclosure/dealinstruc/closed/c/c_20251222_10802510.shtml
# https://www.szse.cn/disclosure/notice/general/t20261223_624535.html
_CN = frozenset("""
2025-01-01 2025-01-28 2025-01-29 2025-01-30 2025-01-31 2025-02-03 2025-02-04 2025-04-04
2025-05-01 2025-05-02 2025-05-05 2025-06-02 2025-10-01 2025-10-02 2025-10-03 2025-10-06 2025-10-07 2025-10-08
2026-01-01 2026-01-02 2026-02-16 2026-02-17 2026-02-18 2026-02-19 2026-02-20 2026-02-23 2026-04-06
2026-05-01 2026-05-04 2026-05-05 2026-06-19 2026-09-25 2026-10-01 2026-10-02 2026-10-05 2026-10-06 2026-10-07
2027-01-01 2027-02-05 2027-02-08 2027-02-09 2027-02-10 2027-02-11 2027-02-12 2027-04-05
2027-05-03 2027-05-04 2027-05-05 2027-06-09 2027-09-15 2027-10-01 2027-10-04 2027-10-05 2027-10-06 2027-10-07
2028-01-03 2028-01-25 2028-01-26 2028-01-27 2028-01-28 2028-01-31 2028-02-01 2028-04-04
2028-05-01 2028-05-02 2028-05-29 2028-10-02 2028-10-03 2028-10-04 2028-10-05 2028-10-06
2029-01-01 2029-02-12 2029-02-13 2029-02-14 2029-02-15 2029-02-16 2029-02-19 2029-04-05
2029-05-01 2029-05-02 2029-06-15 2029-09-21 2029-10-01 2029-10-02 2029-10-03 2029-10-04 2029-10-05
""".split())


# HKEX securities market holidays, including observed substitute holidays.
# https://www.hkex.com.hk/News/HKEX-Calendar
# https://www.info.gov.hk/gia/general/202505/16/P2025051300353.htm
# https://www.info.gov.hk/gia/general/202605/15/P2026051400300.htm
# Projections https://www.timeanddate.com/holidays/hong-kong/2028 and /2029
_HK = frozenset("""
2025-01-01 2025-01-29 2025-01-30 2025-01-31 2025-04-04 2025-04-18 2025-04-21
2025-05-01 2025-05-05 2025-07-01 2025-10-01 2025-10-07 2025-10-29 2025-12-25 2025-12-26
2026-01-01 2026-02-17 2026-02-18 2026-02-19 2026-04-03 2026-04-06 2026-04-07
2026-05-01 2026-05-25 2026-06-19 2026-07-01 2026-10-01 2026-10-19 2026-12-25
2027-01-01 2027-02-08 2027-02-09 2027-03-26 2027-03-29 2027-04-05 2027-05-13
2027-06-09 2027-07-01 2027-09-16 2027-10-01 2027-10-08 2027-12-27
2028-01-26 2028-01-27 2028-01-28 2028-04-04 2028-04-14 2028-04-17 2028-05-01
2028-05-02 2028-05-29 2028-10-02 2028-10-04 2028-10-26 2028-12-25 2028-12-26
2029-01-01 2029-02-13 2029-02-14 2029-02-15 2029-03-30 2029-04-02 2029-04-05
2029-05-01 2029-05-21 2029-07-02 2029-10-01 2029-10-16 2029-12-25 2029-12-26
""".split())

# NYSE regular session closures, including the Carter memorial day.
# https://www.nyse.com/trade/hours-calendars
_US = frozenset("""
2025-01-01 2025-01-09 2025-01-20 2025-02-17 2025-04-18 2025-05-26 2025-06-19 2025-07-04 2025-09-01 2025-11-27 2025-12-25
2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07 2026-11-26 2026-12-25
2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18 2027-07-05 2027-09-06 2027-11-25 2027-12-24
2028-01-17 2028-02-21 2028-04-14 2028-05-29 2028-06-19 2028-07-04 2028-09-04 2028-11-23 2028-12-25
2029-01-01 2029-01-15 2029-02-19 2029-03-30 2029-05-28 2029-06-19 2029-07-04 2029-09-03 2029-11-22 2029-12-25
""".split())
_CLOSED = {"CN": _CN, "HK": _HK, "US": _US}


def _market(market):
    key = _ALIASES.get(market, market)
    if key not in ZONES:
        raise ValueError("未知交易市场")
    return key


def _day(market, d):
    if isinstance(d, datetime):
        if d.utcoffset() is None:
            raise ValueError("行情时刻必须标明时区")
        return d.astimezone(ZoneInfo(ZONES[market])).date()
    return d if isinstance(d, date) else date.fromisoformat(d)


def covers(market, d):
    return START <= _day(_market(market), d) <= END


def is_trading_day(market, d):
    key = _market(market)
    d = _day(key, d)
    if not START <= d <= END:
        logging.getLogger(__name__).warning("%s calendar does not cover %s, using weekdays", key, d)
    return d.weekday() < 5 and d.isoformat() not in _CLOSED[key]


def last_session(market, at):
    """Most recent session opened by at, or on/before a date."""
    key = _market(market)
    d = _day(key, at)
    if isinstance(at, datetime):
        local = at.astimezone(ZoneInfo(ZONES[key]))
        if (local.hour, local.minute) < (9, 30):
            d -= timedelta(days=1)
    while not is_trading_day(key, d):
        d -= timedelta(days=1)
    return d


def sessions_between(market, a, b):
    """Signed count of trading days in (a, b]."""
    key = _market(market)
    a, b = _day(key, a), _day(key, b)
    if b < a:
        return -sessions_between(key, b, a)
    return sum(is_trading_day(key, a + timedelta(days=i)) for i in range(1, (b - a).days + 1))


def recent(market, quoted, at):
    """Freshness of a dated mark. Raw snapshot clocks are checked separately."""
    key = _market(market)
    quoted = _day(key, quoted)
    latest = last_session(key, at)
    return (quoted <= latest and (latest - quoted).days <= 10
            and sessions_between(key, quoted, latest) <= MAX_SESSIONS)


def stale_mark(market, quoted, at):
    """Age of an admitted date-only quote, which may use today's date before open."""
    return _day(_market(market), quoted) < last_session(market, at) and not recent(market, quoted, at)
