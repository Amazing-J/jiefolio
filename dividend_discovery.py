"""Tenant-local dividend-stock screens computed from independently cached data."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime
import copy
import hashlib
import json
import re
import threading
import refresh_policy
import uuid

from connectors import canonical, market_currency, TZ
from portfolio_tools import cash_dividend_evidence, finite_number as _number, market_quote_evidence, now, today

MARKETS = {'CNY': 'A股', 'HKD': '港股', 'USD': '美股'}
DEFAULT_CANDIDATES = ()


def init_schema(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS dividend_discovery_cache(
        symbol TEXT,currency TEXT,data TEXT NOT NULL,updated_at TEXT NOT NULL,
        error TEXT NOT NULL DEFAULT '',PRIMARY KEY(symbol,currency));
      CREATE TABLE IF NOT EXISTS dividend_discovery_state(key TEXT PRIMARY KEY,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS dividend_discovery_selections(
        watch_id TEXT PRIMARY KEY,symbol TEXT NOT NULL,currency TEXT NOT NULL,
        selected_at TEXT NOT NULL,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS dividend_discovery_runs(
        id TEXT PRIMARY KEY,market TEXT NOT NULL,as_of TEXT NOT NULL,
        fingerprint TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,
        UNIQUE(market,fingerprint));
    ''')


def identity(symbol, currency):
    if currency not in MARKETS or not isinstance(symbol, str):
        raise ValueError('请选择股票市场及有效代码')
    value = canonical(symbol.strip(), currency)
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,24}', value) or market_currency(value) != currency:
        raise ValueError('股票代码与市场币种不符')
    return value, currency


def _state(store, **values):
    with store.db() as db:
        for key, value in values.items():
            db.execute('INSERT OR REPLACE INTO dividend_discovery_state VALUES(?,?)',
                       (key, json.dumps(value, ensure_ascii=False, allow_nan=False)))


def _load(store):
    with store.db() as db:
        control = {r['key']: json.loads(r['data']) for r in db.execute('SELECT * FROM dividend_discovery_state')}
        cached = [{**json.loads(r['data']), '_error': r['error'], 'updated_at': r['updated_at']}
                  for r in db.execute('SELECT * FROM dividend_discovery_cache ORDER BY currency,symbol')]
    return control, cached


def candidates(store, state=None):
    import stock_analysis
    values = {(s, c): dict(symbol=s, currency=c, name=n, issuer_id=i, region=r, origin='默认观察名单')
              for s, c, n, i, r in DEFAULT_CANDIDATES}
    for subject in stock_analysis.subjects(store, state).values():
        key = subject['symbol'], subject['currency']
        seed = values.get(key, {})
        values[key] = {**seed, 'symbol': key[0], 'currency': key[1], 'name': subject['name'],
                       'origin': '持仓／自选', 'issuer_id': seed.get('issuer_id', key[0]),
                       'region': seed.get('region', 'OTHER')}
    # Watch strategy labels do not establish a security's company/ETF identity.
    # Keep all active exchange-traded non-bond watches in the same observation
    # universe; the original provider security type still gates company scores.
    with store.db() as db:
        watches = [dict(r) for r in db.execute("SELECT * FROM watchlist WHERE provider='yahoo' AND active=1")]
    for watch in watches:
        if watch.get('asset_class') in ('short_bond', 'bond', 'long_bond'):
            continue
        try:
            key = identity(watch['symbol'], watch['currency'])
        except ValueError:
            continue
        seed = values.get(key, {})
        values[key] = {**seed, 'symbol': key[0], 'currency': key[1], 'name': watch['name'],
                       'origin': '持仓／自选', 'issuer_id': seed.get('issuer_id', key[0]),
                       'region': seed.get('region', watch.get('region') or 'OTHER')}
    for row in _load(store)[1]:
        key = row['symbol'], row['currency']
        values.setdefault(key, dict(symbol=key[0], currency=key[1], name=row.get('name', key[0]),
                                    issuer_id=row.get('issuer_id', key[0]), region=row.get('region', 'OTHER'), origin='补充代码'))
    return values


def _watch_rows(store, state):
    try:
        rows = store.tools.watches(state)
    except (ValueError, TypeError, OverflowError):
        # The legacy watch enrichment can fail on a malformed cached date or
        # numeric field. Preserve the personal fields while the stricter fusion
        # layer below rejects that quote, instead of losing the entire board.
        with store.db() as db:
            profiles = {(r['provider'], r['symbol'], r['currency']):
                        {**json.loads(r['data']), 'error': r['error']} for r in db.execute('SELECT * FROM market_profiles')}
            original = [dict(r) for r in db.execute('SELECT * FROM watchlist ORDER BY created_at DESC')]
        rows = []
        for raw in original:
            profile = profiles.get((raw['provider'], raw['symbol'], raw['currency']), {})
            try:
                row = store.tools._enrich(raw, profile, state['positions'])
            except (ValueError, TypeError, OverflowError):
                row = store.tools._enrich(raw, {}, state['positions'])
                row['profile'] = profile
            rows.append(row)
    result = {}
    for row in rows:
        if row.get('provider') != 'yahoo' or row.get('asset_class') in ('short_bond', 'bond', 'long_bond'):
            continue
        try:
            key = identity(row.get('symbol'), row.get('currency'))
        except ValueError:
            continue
        if key not in result or (row.get('active') and not result[key].get('active')):
            result[key] = row
    return result


def _watch_context(row, watch):
    """Overlay tenant-owned targets only after independent scores are computed."""
    symbol, currency = row['symbol'], row['currency']
    original_profile = (watch or {}).get('profile') or {}
    profile = {key: original_profile.get(key) for key in (
        'symbol', 'currency', 'price', 'quote_date', 'date', 'source', 'quote_source',
        'pe_ttm', 'pb', 'valuation_as_of', 'valuation_source', 'error', 'history_error',
        'ttm_dividend', 'ttm_as_of', 'ttm_source', 'dividend_source', 'history_complete', 'split_warning', 'price_basis') if key in original_profile}
    for key in ('price', 'pe_ttm', 'pb', 'ttm_dividend'):
        if key in profile:
            profile[key] = _number(profile[key])
    ranking_quote = dict(row.get('quote') or {})
    if row.get('_error'):
        ranking_quote['error'] = row['_error']
    candidates = [market_quote_evidence(original_profile, symbol, currency, 'watch_profile'),
                  market_quote_evidence(ranking_quote, symbol, currency, 'ranking_quote')]
    valid = [value for value in candidates if value['available']]
    chosen = max(valid, key=lambda value: (value['date'], value['origin']=='watch_profile'), default=None)
    display = chosen or max(candidates, key=lambda value: (value['date'] or '', value['origin']=='watch_profile'))
    quote_issues = [] if chosen else list(dict.fromkeys(issue for value in candidates for issue in value['issues']))
    if chosen and chosen['origin'] == 'watch_profile':
        quote = dict(row.get('quote') or {})
        quote.update(price=chosen['price'], date=chosen['date'], currency=currency, source=chosen['source'],
                     price_basis='同一证券、同币种的自选行情；评分历史指标保持原共同基准')
        # A new quote is not evidence that an older PE/PB was refreshed.
        try:
            valuation_day = date.fromisoformat(str(profile.get('valuation_as_of'))[:10])
            if valuation_day > date.fromisoformat(today()):
                raise ValueError('future valuation')
        except (ValueError, TypeError):
            valuation_day = None
        if valuation_day and any(profile.get(key) is not None for key in ('pe_ttm', 'pb')):
            for key in ('pe_ttm', 'pb'):
                if profile.get(key) is not None:
                    quote[key] = profile[key]
            quote['valuation_as_of'] = valuation_day.isoformat()
            quote['valuation_source'] = profile.get('valuation_source') or chosen['source']
        row['quote'] = quote
    notes = []
    raw_levels = (watch or {}).get('target_prices') or []
    levels = [dict(price=_number(level.get('price'), 0), confirmed=level.get('confirmed') is True)
              for level in raw_levels if isinstance(level, dict)]
    confirmed = [_number(level['price'], 0) for level in levels if level['confirmed'] and level['price'] is not None and level['price'] > 0]
    target = max(confirmed, default=None)
    target_yield = _number((watch or {}).get('target_yield'), .000001)
    if target_yield is not None and target_yield > 100:
        target_yield = None
    invalid_targets = (any(level['confirmed'] and (level['price'] is None or level['price']<=0) for level in levels)
                       or ((watch or {}).get('target_yield') not in (None, '') and target_yield is None))
    cash = cash_dividend_evidence(original_profile, chosen)
    annual = cash['annual'] if cash else None
    yield_entry = _number(annual/(target_yield/100)) if target_yield and cash else None
    ttm_valid = cash is not None and (target_yield is None or yield_entry is not None)
    thresholds = [value for value in (target, yield_entry) if value is not None]
    entry = min(thresholds) if thresholds and (target_yield is None or ttm_valid) and not invalid_targets else None
    available = bool(chosen)
    archived = bool(watch and not watch.get('active'))
    condition = 'archived' if archived else 'unknown' if not available or invalid_targets or (target_yield and not ttm_valid) else 'unset' if not thresholds else 'reached' if chosen['price'] <= entry else 'waiting'
    if invalid_targets:
        notes.append('已填写的条件有无效数值，待核验后再判断达标')
    if target_yield and not ttm_valid:
        notes.append('最低股息率条件缺同源、有效且完整的自选TTM现金资料，暂不判断联合达标')
    elif target_yield and annual == 0:
        notes.append('已核验的TTM现金派息为0，最低股息率条件暂不满足')
    if any(not level['confirmed'] for level in levels):
        notes.append('未确认目标价仅展示，不参与目标距离或达标状态')
    if not available:
        notes.append('目标距离及条件状态等待有效的同证券、同币种报价')
    status = dict(quote_price=display['price'], quote_date=display['date'], quote_source=display['source'],
                  quote_currency=display['currency'], quote_available=available, quote_issues=quote_issues,
                  confirmed_target_price=target,
                  price_distance=chosen['price']/target-1 if chosen and target else None,
                  condition=condition, entry_price=entry,
                  entry_distance=chosen['price']/entry-1 if chosen and entry and entry>0 else None,
                  target_yield=target_yield, ttm_source=cash['source'] if ttm_valid else None,
                  ttm_as_of=cash['as_of'] if ttm_valid else None, notes=notes)
    personal = None
    if watch:
        personal = {key: copy.deepcopy(watch.get(key)) for key in (
            'id', 'name', 'provider', 'asset_class', 'strategy', 'region', 'issuer', 'investment_style',
            'note', 'active', 'created_at')}
        personal.update(symbol=symbol, currency=currency, archived=archived, target_prices=levels,
                        target_price=target, target_yield=target_yield, condition=condition,
                        distance=status['entry_distance'], entry_price=entry,
                        yield_entry_price=yield_entry, ttm_yield=_number(annual/chosen['price']) if ttm_valid else None)
    row.update(watch=personal, watch_profile=profile, target_status=status, target_prices=levels,
               target_price=target, target_yield=target_yield, note=(watch or {}).get('note') or '',
               condition=condition, distance=status['entry_distance'], entry_price=entry)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _ranked(cached):
    import dividend_stock_scoring
    inputs = []
    for raw in cached:
        value = copy.deepcopy(raw)
        if raw.get('_error'):
            value['history_error'] = '本次更新失败，保留旧资料及日期：'+raw['_error']
        inputs.append(value)
    return dividend_stock_scoring.rank_stocks(inputs, as_of=today())


def _freeze(store):
    control, cached = _load(store)
    for market in MARKETS:
        rows = [r for r in _ranked([f for f in cached if f['currency'] == market]) if r.get('rank') is not None]
        if not rows:
            continue
        payload = dict(model_version=rows[0]['model_version'], market=market,
                       as_of=max(r['metrics']['as_of'] for r in rows),
                       peers=sorted(r['symbol'] for r in rows),
                       ranks={r['symbol']: dict(rank=r['rank'], score=r['score']) for r in rows})
        fingerprint = _hash(payload)
        with store.db() as db:
            db.execute('INSERT OR IGNORE INTO dividend_discovery_runs VALUES(?,?,?,?,?,?)',
                (uuid.uuid4().hex, market, payload['as_of'], fingerprint, json.dumps(payload, ensure_ascii=False), now()))


def _changes(store, rows, market):
    scored = [r for r in rows if r.get('rank') is not None]
    if not scored:
        return
    dt = max(r['metrics']['as_of'] for r in scored)
    with store.db() as db:
        old = db.execute('SELECT data FROM dividend_discovery_runs WHERE market=? AND as_of<? ORDER BY as_of DESC,created_at DESC LIMIT 1', (market, dt)).fetchone()
    previous = json.loads(old[0]) if old else None
    peers = sorted(r['symbol'] for r in scored)
    for row in scored:
        if not previous:
            change = dict(status='new', delta=None, previous_date=None, reason='尚无上一数据日的可比榜单')
        elif previous['model_version'] != row['model_version'] or previous['peers'] != peers:
            change = dict(status='incomparable', delta=None, previous_date=previous['as_of'], reason='模型或比较样本变化，不计算升降')
        else:
            before = previous['ranks'].get(row['symbol'])
            delta = before['rank']-row['rank'] if before else None
            change = dict(status='new' if delta is None else 'up' if delta>0 else 'down' if delta<0 else 'same',
                          delta=delta, previous_date=previous['as_of'], reason='同市场、同模型及样本，与上一数据日比较')
        row['rank_change'] = change


def summary(store, market='CNY'):
    import dividend_stock_scoring
    if market not in MARKETS:
        raise ValueError('请选择港股、A股或美股')
    control, cached = _load(store)
    state = store.overview()
    universe = candidates(store, state)
    by_watch = _watch_rows(store, state)
    # Archived observations remain available in their explicit filter even if
    # their public research was never refreshed; reading does not reactivate them.
    for key, watch in by_watch.items():
        universe.setdefault(key, dict(symbol=key[0], currency=key[1], name=watch['name'],
                                      issuer_id=key[0], region=watch.get('region') or 'OTHER', origin='自选观察'))
    import stock_analysis
    subjects = stock_analysis.subjects(store, state)
    with store.db() as db:
        research_cache={(r['symbol'],r['currency']):json.loads(r['data']) for r in
                        db.execute('SELECT symbol,currency,data FROM stock_research_cache WHERE currency=?',(market,))}
    original_cache={(r['symbol'],r['currency']):r for r in cached}
    records = [f for f in cached if f['currency'] == market]
    present = {f['symbol'] for f in records}
    for key, seed in universe.items():
        if key[1] == market and key[0] not in present:
            records.append({**seed, 'history': [], 'dividends': [], 'security_type': None,
                            'errors': ['尚未获取原始历史及财报'], 'updated_at': None})
    rows = _ranked(records)
    _changes(store, rows, market)
    # Ranking representatives deliberately have one vote per issuer. Keep a
    # watched sibling listing as an independent personal observation so its
    # own market price/targets are not silently attached to the representative.
    present = {(row['symbol'], row['currency']) for row in rows}
    for representative in list(rows):
        for listing in representative.get('share_listings', []):
            key = listing.get('symbol'), listing.get('currency')
            if key in present or (key not in by_watch and '|'.join(key) not in subjects):
                continue
            original = next((record for record in records if (record['symbol'], record['currency'])==key), None)
            if original is None:
                continue
            sibling = dividend_stock_scoring.analyze_stock(original, as_of=today())
            issue = '同一发行人由'+representative['symbol']+'代表排名；此行只保留本代码的自选观察与目标'
            sibling.update(score=None, rank=None, rankable=False, representative_symbol=representative['symbol'],
                           eligibility=dict(status='observation', issues=[issue]), rank_issues=[issue])
            rows.append(sibling)
            present.add(key)
    items, pending, excluded = [], [], []
    for raw in rows:
        row = {k: v for k, v in raw.items() if k not in ('history', 'dividends')}
        row['name'] = raw.get('display_name') or raw.get('name') or raw['symbol']
        key = row['symbol'], row['currency']
        subject = subjects.get('|'.join(key), {})
        watch = by_watch.get(key)
        held = subject.get('positions') or (watch or {}).get('positions') or []
        row.update(key='|'.join(key), market=market, held=bool(held), position_ids=[p['id'] for p in held],
                   holding_count=len(held), watch_id=watch['id'] if watch else None,
                   watched=bool(watch), archived=bool(watch and not watch['active']),
                   can_analyze=bool(subject) or stock_analysis._ranking_company_allowed(
                       key[0],key[1],original_cache.get(key),research_cache.get(key)))
        row.setdefault('source_url', 'https://finance.yahoo.com/quote/'+row['symbol']+'/')
        row['gaps'] = list(dict.fromkeys([*row.get('gaps', []), *row.get('errors', []), *row.get('rank_issues', [])]))
        row.setdefault('quote', {})
        _watch_context(row, watch)
        if row.get('score') is not None:
            items.append(row)
        elif (row.get('eligibility') or {}).get('status') in ('excluded', 'ineligible'):
            excluded.append(row)
        else:
            pending.append(row)
    items.sort(key=lambda r: (r.get('rank') or 9999, r['symbol']))
    progress = control.get('progress', {})
    dates = [r.get('metrics', {}).get('as_of') for r in items+pending+excluded]
    ranked_dates = [r['metrics']['as_of'] for r in items if r.get('rank') is not None]
    primary_dates = ranked_dates or [r.get('metrics', {}).get('as_of') for r in items]
    sleeve = state['dividend_sleeve']
    method = copy.deepcopy(dividend_stock_scoring.METHOD)
    method.setdefault('name', '现金派息历史粗筛分')
    method.setdefault('note', '从原始现金派息、年度盈利和调整日线独立计算；并非未来股息承诺或派息安全评级。')
    return dict(items=items, unranked=pending, excluded=excluded, market=market, markets=MARKETS,
        initialized=bool(control.get('market_updates', {}).get(market)), running=getattr(store, 'dividend_discovery_running', False),
        updated_at=control.get('market_updates', {}).get(market), as_of=max((d for d in primary_dates if d), default=None),
        latest_source_date=max((d for d in dates if d), default=None),
        model_version=method.get('version'), method=method, progress=progress, error=control.get('error', ''), primary_market='CNY',
        coverage=dict(candidates=len(rows), scored=len(items), ranked=sum(r.get('rank') is not None for r in items), pending=len(pending), excluded=len(excluded),
                      processed=progress.get('processed', 0), total=progress.get('total', 0)),
        sources=[dict(name='Yahoo Finance · 原始图表现金事件与调整日线', url='https://finance.yahoo.com/',
                      date=max((d for d in dates if d), default=None), status='active' if cached else 'pending',
                      note='事件按源图表币种；普通／特别未分开。云端可读取Mac同步的同源公开原始响应，实际行情日与采集日分别保留。Mac离线或来源失效时不会刷新采集日期。'),
                 dict(name='Yahoo Finance · 标明财报期及原币的年度净利润', url='https://finance.yahoo.com/',
                      status='active' if cached else 'pending', note='只比较公司自身同币种年度盈利趋势，不拼算跨币种EPS或派息覆盖率。'),
                 dict(name='既有富途／行情缓存 · 报价与估值补充', status='available_if_configured',
                      note='PE/PB按取得日期独立显示；未取得留空，不参与历史总分，也不更新账本估值。')],
        portfolio_context=dict(weight=sleeve['weight'], target_percent=sleeve['target_percent'], confirmed=sleeve['confirmed'],
                               gap_cny=sleeve['gap'], note='榜单与自选不增加资产；红利策略目标沿用已确认设置。'),
        universe_method='候选范围包括当前个股持仓、有效自选及补充代码，排名仅限这些候选标的。',
        schedule=refresh_policy.schedule_label('research')+' 原始行情每日两批、年度金额每周检查；本机每15分钟仅检查到期或新增任务，收到新原始资料自动重算。', next_run=refresh_policy.next_run(kind='research'))


def _cached_profiles(store):
    result = {}
    with store.db() as db:
        for row in db.execute("SELECT * FROM market_profiles WHERE provider='yahoo'"):
            try:
                key = identity(row['symbol'], row['currency'])
                value = json.loads(row['data'])
                if not row['error'] and value.get('currency', key[1]) == key[1]:
                    result[key] = value
            except (ValueError, TypeError):
                continue
    return result


def _run(store, market=None, selected=None, fetcher=None):
    import dividend_stock_data
    try:
        _state(store, enabled=True, error='', public_cache_generation=_public_generation())
        pool = candidates(store)
        if selected:
            pool = {selected: pool.get(selected, dict(symbol=selected[0], currency=selected[1], name=selected[0],
                                                      issuer_id=selected[0], region='OTHER', origin='补充代码'))}
        elif market:
            pool = {k: v for k, v in pool.items() if k[1] == market}
        profiles = _cached_profiles(store)
        with store.db() as db:
            native = store.get_settings(db).get('stock_source') == 'futu'
        # Native snapshots are optional supplements. They are never written to
        # the holdings or used as replacements for dated total-return history.
        def fetch(seed):
            key = seed['symbol'], seed['currency']
            profile = profiles.get(key, {})
            if native and fetcher is None and not profile.get('pe_ttm'):
                try:
                    profile = store.integrations.profile(key[0], lambda _: {})
                except Exception:
                    pass
            value = dividend_stock_data.fetch_stock(key[0], key[1], fetcher=fetcher, quote_profile=profile, as_of=today())
            if value.get('symbol') != key[0] or value.get('currency') != key[1]:
                raise ValueError('公开股票资料的代码或币种不匹配')
            merged = {**seed, **value, 'display_name': seed['name']}
            for field in ('issuer_id', 'region', 'sector', 'is_reit'):
                if merged.get(field) is None and seed.get(field) is not None:
                    merged[field] = seed[field]
            return merged
        _state(store, progress=dict(processed=0, total=len(pool)))
        errors = []
        with ThreadPoolExecutor(max_workers=3) as executor:
            jobs = {executor.submit(fetch, seed): key for key, seed in pool.items()}
            for processed, future in enumerate(as_completed(jobs), 1):
                key = jobs[future]
                try:
                    value = future.result()
                    with store.db() as db:
                        old = db.execute('SELECT data FROM dividend_discovery_cache WHERE symbol=? AND currency=?', key).fetchone()
                        previous = json.loads(old[0]) if old else {}
                        old_history, new_history = previous.get('history') or [], value.get('history') or []
                        if old_history and (not new_history or max(r['date'] for r in new_history) < max(r['date'] for r in old_history)):
                            raise ValueError('本次日线缺失或日期倒退，保留已有历史资料')
                        if old_history and (previous.get('dividend_coverage') or {}).get('complete') is True \
                                and (value.get('dividend_coverage') or {}).get('complete') is not True:
                            raise ValueError('本次现金事件覆盖或解析未通过，保留原图表、现金记录及数据日期')
                        old_reports = (previous.get('financials') or {}).get('reports') or []
                        new_reports = (value.get('financials') or {}).get('reports') or []
                        if old_reports:
                            merged = {(r['period_end'], r.get('currency')): r for r in old_reports}
                            for report in new_reports:
                                report_key = report['period_end'], report.get('currency')
                                merged[report_key] = {**merged.get(report_key, {}),
                                    **{field: value for field, value in report.items() if value is not None}}
                            value.setdefault('financials', {})['reports'] = sorted(merged.values(), key=lambda r: r['period_end'], reverse=True)
                            if not new_reports:
                                for field in ('source_url', 'source', 'currency', 'note'):
                                    value['financials'][field] = (previous.get('financials') or {}).get(field)
                                value.setdefault('errors', []).append('本次年度财报缺失，沿用原报告及其日期')
                        db.execute('INSERT OR REPLACE INTO dividend_discovery_cache VALUES(?,?,?,?,?)',
                                   (*key, json.dumps(value, ensure_ascii=False, allow_nan=False), now(), ''))
                except Exception as exc:
                    error = str(exc)[:220]
                    errors.append(key[0]+'：'+error)
                    with store.db() as db:
                        old = db.execute('SELECT data FROM dividend_discovery_cache WHERE symbol=? AND currency=?', key).fetchone()
                        value = old[0] if old else json.dumps({**pool[key], 'history': [], 'dividends': [], 'errors': []}, ensure_ascii=False)
                        db.execute('INSERT OR REPLACE INTO dividend_discovery_cache VALUES(?,?,?,?,?)', (*key, value, now(), error))
                _state(store, progress=dict(processed=processed, total=len(pool)))
        control = _load(store)[0]
        updated = dict(control.get('market_updates', {}))
        if selected is None:
            for curr in {key[1] for key in pool}:
                updated[curr] = now()
        _state(store, market_updates=updated, updated_at=now(), error='；'.join(errors[:5]))
        _freeze(store)
    except Exception as exc:
        _state(store, error='红利股票资料更新失败：'+str(exc)[:220])
    finally:
        store.dividend_discovery_running = False
        store.dividend_discovery_lock.release()


def start_refresh(store, data=None, fetcher=None, background=True):
    data = data or {}
    if not isinstance(data, dict) or set(data)-{'market', 'symbol', 'currency'}:
        raise ValueError('红利榜单更新参数无效')
    market, selected = data.get('market'), None
    if market is not None and market not in MARKETS:
        raise ValueError('股票市场无效')
    if 'symbol' in data or 'currency' in data:
        selected = identity(data.get('symbol'), data.get('currency'))
        if market and market != selected[1]:
            raise ValueError('补充股票代码与所选市场不符')
    if not store.dividend_discovery_lock.acquire(blocking=False):
        return dict(ok=True, running=True)
    store.dividend_discovery_running = True
    at = datetime.now(TZ)
    slot = refresh_policy.slot(at,'research')
    if slot:
        _state(store, attempt=at.date().isoformat()+'/'+slot)
    if background:
        threading.Thread(target=_run, args=(store, market, selected, fetcher), daemon=True).start()
    else:
        _run(store, market, selected, fetcher)
    return dict(ok=True, running=getattr(store, 'dividend_discovery_running', False))


def add_watch(store, data):
    if not isinstance(data, dict) or set(data)-{'symbol', 'currency'}:
        raise ValueError('红利自选参数无效')
    symbol, curr = identity(data.get('symbol'), data.get('currency'))
    value = next((r for r in _load(store)[1] if r['symbol'] == symbol and r['currency'] == curr), None)
    if not value or value.get('security_type') != 'EQUITY':
        raise ValueError('请先获取并核验该股票的真实档案')
    with store.lock:
        with store.db() as db:
            old = db.execute("SELECT id,active FROM watchlist WHERE symbol=? AND currency=? AND provider='yahoo'", (symbol, curr)).fetchone()
        if old:
            return dict(id=old['id'], already_exists=True, archived=not bool(old['active']))
        result = summary(store, curr)
        selected = next((r for r in result['items']+result['unranked']+result['excluded'] if r['symbol'] == symbol
                         or any(s.get('symbol') == symbol for s in r.get('share_listings', []))), None)
        if selected is None:
            raise ValueError('该股票尚未形成可回看的筛选记录')
        snapshot = {k: selected.get(k) for k in ('symbol', 'currency', 'name', 'score', 'rank', 'metrics', 'model_version',
                       'score_components', 'factor_basis', 'eligibility', 'risks', 'gaps', 'source_url')}
        snapshot.update(selected_symbol=symbol, selected_at=now(), method=result['method'])
        snapshot.update(representative_symbol=selected['symbol'], share_listings=selected.get('share_listings', []))
        score = selected.get('score')
        note = '红利股票观察 · '+today()+'；'+('现金派息历史粗筛分 '+str(score)+'。' if score is not None else '资料或红利条件待核验。')
        with store.db() as db:
            ident = store.tools.save_watch(dict(name=value.get('display_name') or value.get('name') or symbol,
                symbol=symbol, currency=curr, provider='yahoo', asset_class='equity', strategy='direct',
                region=value.get('region', 'OTHER'), investment_style='dividend', issuer=value.get('issuer_id') or '', note=note), db=db)
            db.execute('INSERT INTO dividend_discovery_selections VALUES(?,?,?,?,?)',
                       (ident, symbol, curr, now(), json.dumps(snapshot, ensure_ascii=False, allow_nan=False)))
    return dict(id=ident, already_exists=False, archived=False)


def enrich_watches(store, watches):
    with store.db() as db:
        selections = {r['watch_id']: json.loads(r['data']) for r in db.execute('SELECT * FROM dividend_discovery_selections')}
    for watch in watches:
        if watch['id'] in selections:
            watch['dividend_screening_snapshot'] = selections[watch['id']]
    return watches


def _public_generation():
    from storage import cache_path
    try:
        return cache_path('dividend-sources/sync-generation').read_text()[:80].strip()
    except OSError:
        return ''


def due(store, at=None):
    at = (at or datetime.now(TZ)).astimezone(TZ)
    slot = refresh_policy.slot(at,'research')
    if getattr(store, 'dividend_discovery_running', False):
        return False
    with store.db() as db:
        auto = db.execute("SELECT value FROM settings WHERE key='auto_sync'").fetchone()
        if not auto or not json.loads(auto[0]):
            return False
        control = {r['key']: json.loads(r['data']) for r in db.execute("""
            SELECT key,data FROM dividend_discovery_state
            WHERE key IN ('enabled','attempt','cadence_version','public_cache_generation')""")}
    if control.get('enabled') is False:
        return False
    if 'enabled' not in control and not slot:
        return False
    generation = _public_generation()
    if generation and generation != control.get('public_cache_generation'):
        _state(store, enabled=True,public_cache_generation=generation,cadence_version=refresh_policy.VERSION,
               **({'attempt':refresh_policy.attempt(at,'public')} if refresh_policy.slot(at,'public') else {}))
        start_refresh(store)
        return True
    if not slot:
        return False
    attempt = at.date().isoformat()+'/'+slot
    if control.get('attempt') == attempt and control.get('cadence_version')==refresh_policy.VERSION:
        return False
    _state(store, enabled=True,attempt=attempt,cadence_version=refresh_policy.VERSION)
    start_refresh(store)
    return True
