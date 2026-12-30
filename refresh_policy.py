"""Low-frequency preparation windows, independent of page visits.

Windows are collection opportunities, not exchange calendars or guarantees that
a provider has published new observations. Original data dates remain decisive.
"""
from datetime import datetime, timedelta, timezone

TZ = timezone(timedelta(hours=8))
VERSION = 'daily-preparation-v1'
WINDOWS = {
    'public': (('morning', 7, 30), ('asia', 17, 30)),
    'quotes': (('morning', 9, 5), ('asia', 16, 30)),
    'research': (('morning', 8, 30), ('asia', 18, 30)),
    'nav': (('morning', 8, 30), ('evening', 22, 30)),
    'fund_screen': (('daily', 9, 0),),
    'benchmark': (('daily', 8, 45),),
}


def slot(at=None, kind='research'):
    """Return the latest elapsed window today; do not replay missed old batches."""
    if kind not in WINDOWS:
        raise ValueError('未知的更新任务类别')
    at = at or datetime.now(TZ)
    if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
        raise ValueError('更新时刻必须标明时区')
    local = at.astimezone(TZ)
    due = [name for name, hour, minute in WINDOWS[kind]
           if (local.hour, local.minute) >= (hour, minute)]
    return due[-1] if due else None


def attempt(at, kind='research'):
    name = slot(at, kind)
    return at.astimezone(TZ).date().isoformat()+'/'+name if name else None


def next_run(at=None, kind='research'):
    at = (at or datetime.now(TZ)).astimezone(TZ)
    for offset in (0, 1):
        day = at.date()+timedelta(days=offset)
        for _, hour, minute in WINDOWS[kind]:
            value = datetime.combine(day, datetime.min.time(), TZ).replace(hour=hour, minute=minute)
            if value > at:
                return value.isoformat(timespec='seconds')


def schedule_label(kind):
    return '开启自动更新时，每日'+ '／'.join(f'{h:02d}:{m:02d}' for _,h,m in WINDOWS[kind])+'（北京时间）后台准备；页面只读取已保存结果。'


def quote_due(slot_name, currency, recent_close, *, missing=False):
    """Keep linked account checks independent of exchange quote collection.

    Morning prioritizes US close and FX. Mainland marks already covering
    the last session do not need another pre-open price or profile request.
    Retain catch-up for unpriced holdings and missing previous closes.
    """
    return slot_name != "morning" or currency != "CNY" or missing or not recent_close
