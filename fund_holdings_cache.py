"""Shared official fund originals; reads never fetch or inspect another ledger.

Only public fund symbols and provider responses are stored here. All personal
weights and risk calculations stay in the requesting user's Store response.
"""
from datetime import datetime, timedelta, timezone
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading

import official_fund_holdings as source

VERSION = 'official-holdings-v1'
from storage import cache_path as public_cache_path
_lock = threading.Lock()
_running = False
_memory = {}
TZ = timezone(timedelta(hours=8))


def _root(root=None):
    return Path(root) if root is not None else Path(os.environ.get('JIEFOLIO_FUND_HOLDINGS_ROOT', public_cache_path('fund-holdings')))


def _now():
    return datetime.now(TZ)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    fd, temporary = tempfile.mkstemp(prefix='.holdings-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(raw)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read(path, limit=9_000_000):
    if path.is_symlink() or path.stat().st_size > limit:
        raise ValueError('公共持仓缓存路径或大小无效')
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError('公共持仓缓存结构无效')
    return value


def load_all(root=None):
    """Parse checked originals only; no queueing or network on page reads."""
    path = _root(root)
    result = {}
    for symbol, fund in source.FUNDS.items():
        file = path/(symbol+'.json')
        try:
            stat = file.stat()
            key = (str(file.resolve()), stat.st_mtime_ns, stat.st_size, _now().date().isoformat())
            with _lock:
                cached = _memory.get(symbol)
            if cached and cached[0] == key:
                result[symbol] = copy.deepcopy(cached[1])
                continue
            envelope = _read(file)
            if envelope.get('symbol') != symbol or envelope.get('url') != fund['url']:
                raise ValueError('公共持仓缓存来源身份不匹配')
            raw = envelope.get('payload')
            digest = hashlib.sha256(json.dumps(raw, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
            if envelope.get('sha256') != digest:
                raise ValueError('公共持仓缓存哈希校验失败')
            stamp = datetime.fromisoformat(envelope['fetched_at'])
            if stamp.tzinfo is None or stamp > _now()+timedelta(minutes=1):
                raise ValueError('公共持仓缓存采集时间无效')
            snapshot = source.fetch_snapshot(symbol, fetcher=lambda _: raw)
            if snapshot.get('status') not in ('available', 'stale'):
                raise ValueError('公共持仓缓存内容未通过校验')
            if stamp.astimezone(TZ).date().isoformat() < snapshot['as_of']:
                raise ValueError('公共持仓快照日期晚于实际采集日期')
            snapshot.update(fetched_at=envelope['fetched_at'], raw_sha256=digest, via='official_public_cache')
            with _lock:
                _memory[symbol] = (key, copy.deepcopy(snapshot))
            result[symbol] = snapshot
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return result


def status(root=None):
    try:
        value = _read(_root(root)/'state.json', 100_000)
    except (OSError, ValueError, TypeError):
        value = {}
    return {**value, 'running': _running, 'schedule': '每日北京时间09:00检查一次；失败保留原持仓日期，可手动更新。'}


def symbols_for(store):
    with store.db() as db:
        rows = db.execute("SELECT symbol,quote_symbol FROM positions WHERE active=1 AND asset_class='equity'").fetchall()
    return sorted({source._symbol(r['quote_symbol'] or r['symbol']) for r in rows
                   if source.supports(r['quote_symbol'] or r['symbol'])})


def write_original(symbol, payload, fetched_at, root=None):
    """Validate/import an already collected public original without redating it."""
    symbol = source._symbol(symbol)
    stamp = datetime.fromisoformat(fetched_at)
    if stamp.tzinfo is None or stamp > _now()+timedelta(minutes=1):
        raise ValueError('公开原始数据采集时刻无效')
    snapshot = source.fetch_snapshot(symbol, fetcher=lambda _: payload)
    if snapshot.get('status') != 'available' or stamp.astimezone(TZ).date().isoformat() < snapshot['as_of']:
        raise ValueError('公开原始数据的证券、日期或内容未通过校验')
    previous = load_all(root).get(symbol)
    if previous and (previous['as_of'] > snapshot['as_of'] or
            previous['as_of'] == snapshot['as_of'] and datetime.fromisoformat(previous['fetched_at']) > stamp):
        raise ValueError('来源持仓日期倒退，保留原快照及采集时间')
    digest = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
    _write(_root(root)/(symbol+'.json'), dict(symbol=symbol, url=source.FUNDS[symbol]['url'],
        fetched_at=fetched_at, sha256=digest, payload=payload))
    return {**snapshot, 'fetched_at': fetched_at, 'raw_sha256': digest}


def import_originals(directory, root=None):
    verified = load_all(directory)
    result = {}
    for symbol, snapshot in verified.items():
        try:
            envelope = _read(Path(directory)/(symbol+'.json'))
            digest = hashlib.sha256(json.dumps(envelope.get('payload'), ensure_ascii=False, sort_keys=True, allow_nan=False).encode()).hexdigest()
            if (envelope.get('symbol') != symbol or envelope.get('url') != snapshot['source_url']
                    or envelope.get('fetched_at') != snapshot['fetched_at']
                    or envelope.get('sha256') != digest or digest != snapshot['raw_sha256']):
                raise ValueError('导入期间原始缓存发生变化，未使用替换内容')
            result[symbol] = write_original(symbol, envelope['payload'], envelope['fetched_at'], root=root)['as_of']
        except (OSError, ValueError, TypeError, KeyError):
            result[symbol] = 'retained_newer_or_invalid'
    return result


def refresh(symbols, root=None, fetcher=None):
    path = _root(root)
    previous = status(path)
    attempted = _now().isoformat(timespec='seconds')
    state = {k: previous[k] for k in ('last_success_at', 'sources') if k in previous}
    state.update(version=VERSION, last_attempt_at=attempted, last_attempt_status='running')
    state.setdefault('sources', {})
    _write(path/'state.json', state)
    reader = fetcher or source._fetch
    ok = True
    for raw_symbol in sorted(set(symbols)):
        if not source.supports(raw_symbol):
            continue
        symbol = source._symbol(raw_symbol)
        captured = []
        def capture(url):
            value = reader(url)
            payload = json.loads(value) if isinstance(value, (bytes, str)) else value
            captured.append(payload)
            return payload
        snapshot = source.fetch_snapshot(symbol, fetcher=capture)
        entry = dict(last_attempt_at=attempted, status='failed', errors=snapshot.get('errors') or [])
        state['sources'][symbol] = entry
        if snapshot.get('status') == 'available' and captured:
            old = load_all(path).get(symbol)
            if old and old.get('as_of', '') > snapshot.get('as_of', ''):
                entry['errors'] = ['来源持仓日期倒退，保留原快照及采集时间']
                ok = False
                continue
            snapshot = write_original(symbol, captured[-1], _now().isoformat(timespec='seconds'), root=path)
            entry.update(status='available', as_of=snapshot['as_of'], fetched_at=snapshot['fetched_at'],
                         records=len(snapshot['holdings']), complete=snapshot['complete'])
        else:
            ok = False
    state['last_attempt_status'] = 'success' if ok else 'partial'
    if ok:
        state['last_success_at'] = _now().isoformat(timespec='seconds')
    _write(path/'state.json', state)
    return state


def start_refresh(store, *, background=True, root=None, fetcher=None, only_symbols=None):
    global _running
    symbols = symbols_for(store)
    if only_symbols is not None:
        symbols = [symbol for symbol in symbols if symbol in only_symbols]
    if not symbols:
        return dict(running=False, error='当前持仓暂无已接入官方持仓源的VOO、QQQ或QQQM。')
    with _lock:
        if _running:
            return dict(running=True)
        _running = True
    def run():
        global _running
        try:
            refresh(symbols, root=root, fetcher=fetcher)
        except Exception as exc:
            value = status(root)
            value.update(last_attempt_status='failed', error=str(exc)[:200])
            _write(_root(root)/'state.json', {k: v for k, v in value.items() if k not in ('running', 'schedule')})
        finally:
            with _lock:
                _running = False
    if background:
        threading.Thread(target=run, name='official-fund-holdings', daemon=True).start()
    else:
        run()
    return dict(running=_running)


def due(store, at=None):
    current = at or _now()
    with store.db() as db:
        if not store.get_settings(db).get('auto_sync'):
            return False
    symbols = symbols_for(store)
    if not symbols:
        return False
    current_status = status()
    attempts = []
    for symbol in symbols:
        try:
            attempts.append(datetime.fromisoformat(current_status.get('sources', {}).get(symbol, {}).get('last_attempt_at', '')))
        except ValueError:
            attempts.append(None)
    due_symbols = [symbol for symbol, last in zip(symbols, attempts)
                   if not last or last.date() != current.date() and current.hour >= 9]
    if not due_symbols:
        return False
    start_refresh(store, only_symbols=due_symbols)
    return True
