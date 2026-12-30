"""Tenant-local public-fund discovery. Rankings never mutate holdings or targets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime
from queue import SimpleQueue
import hashlib
import json
import re
import threading
import time
import weakref
import refresh_policy

import bond_market
from portfolio_tools import now, today

CATEGORIES = {'short_bond': '短债／中短债', 'intermediate_bond': '中长期纯债',
              'fixed_plus': '固收＋', 'bond_index': '债券指数（观察）'}
POOL_PER_CATEGORY = 30
FETCH_WORKERS = 4
METHOD = dict(name='同类历史表现分',
    version='bond-history-v3',
    note='同币种、同类别、相同起止日的1／3／5年完整窗口；现金分红按再投资处理。收益、最大回撤、波动、回撤持续及季度同类表现独立计算并按类别加权。分位低表示本样本中相对靠后，不等于绝对不合格。固收＋独立比较，债券指数只观察；评分不代表未来收益或胜率。',
    weighting_note='按类别分别设置收益、最大回撤、波动、回撤持续及完整季度同类表现的权重；全部分项由原始净值在本地计算。',
    limitations=['默认每类最多30个同名份额组，按基金代码选样；不是全市场榜单。可用六位代码补充候选。',
                 '信用结构、实际久期和杠杆未完整接入；历史表现分不代替这些风险判断。',
                 '至少3个同类合格份额组才评分；A/C合并展示，默认A份额，费用与申赎条件按具体份额核对。',
                 '历史净值已反映基金日常费用；申购、赎回费用未计入历史表现。样本、数据日期及缺口随榜单显示。',
                 '回撤、波动与持续时间可能相关；当前权重表达稳健粗筛偏好，窄样本分位会放大相对差异，尚无独立样本外证据证明预测更优。'])


def init_schema(db):
    db.executescript('''
      CREATE TABLE IF NOT EXISTS fund_discovery_cache(
        code TEXT PRIMARY KEY,data TEXT NOT NULL,updated_at TEXT NOT NULL,error TEXT NOT NULL DEFAULT '');
      CREATE TABLE IF NOT EXISTS fund_discovery_state(key TEXT PRIMARY KEY,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS fund_discovery_selections(
        watch_id TEXT PRIMARY KEY,code TEXT NOT NULL,category TEXT NOT NULL,selected_at TEXT NOT NULL,data TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS fund_discovery_runs(
        id INTEGER PRIMARY KEY,category TEXT NOT NULL,window_years INTEGER NOT NULL,
        as_of TEXT NOT NULL,model_version TEXT NOT NULL,universe_digest TEXT NOT NULL,
        fingerprint TEXT NOT NULL,data TEXT NOT NULL,created_at TEXT NOT NULL,
        UNIQUE(category,window_years,fingerprint));
    ''')


def _read_state(store):
    with store.db() as db:
        return {r['key']: json.loads(r['data']) for r in db.execute('SELECT * FROM fund_discovery_state')}


def _state(store, **values):
    with store.db() as db:
        for key, value in values.items():
            db.execute('INSERT OR REPLACE INTO fund_discovery_state VALUES(?,?)', (key, json.dumps(value, ensure_ascii=False)))


def _cache_rows(db, code=None):
    if code is None:
        rows = db.execute('SELECT * FROM fund_discovery_cache ORDER BY code')
    else:
        rows = db.execute('SELECT * FROM fund_discovery_cache WHERE code=?', (code,))
    for row in rows:
        yield {**json.loads(row['data']), 'updated_at': row['updated_at'], 'fetch_error': row['error']}


def _cached(store):
    with store.db() as db:
        return list(_cache_rows(db))


def _family(fund):
    # Same full product name with only an explicit terminal share label removed.
    name = str(fund.get('name') or fund['code']).replace(' ', '')
    return re.sub(r'(?:A/B|[ABCDEIRY](?:类)?|[（(][ABCDEIRY]类?[）)])$', '', name), fund.get('category', 'unknown')


def _prepare(funds):
    # Only the preferred share needs a full history for ranking. Keep the same
    # A-first, then code ordering for both the representative and all siblings.
    def priority(f):
        return not bool(re.search(r'A(?:类)?$', f.get('name', ''))), f['code']

    groups = {}
    representatives = {}
    for original in funds:
        key = _family(original)
        if key not in representatives or priority(original) < priority(representatives[key]):
            representatives[key] = original
        share = dict(code=original['code'], name=original.get('name', original['code']), fees=original.get('fees', {}),
                     purchase_status=original.get('purchase_status'), source_url=original.get('source_url'),
                     risk_profile=original.get('risk_profile'), nav_date=(original.get('nav_history') or [{}])[-1].get('date'))
        groups.setdefault(key, []).append(share)
    selected = []
    for key, values in groups.items():
        chosen = dict(representatives[key])
        if chosen.get('fetch_error'):
            chosen['history_error'] = '本次更新失败，保留旧资料：' + chosen['fetch_error']
        chosen['share_classes'] = sorted(values, key=priority)
        selected.append(chosen)
    return selected


def _fit(state, category, held=False):
    if held:
        return dict(label='已持有该份额', note='可与现仓比较；自选与榜单不增加资产。')
    if category == 'fixed_plus':
        return dict(label='含权益风险，独立评估', note='固收＋可能持有股票或可转债，不能直接填补纯债配置缺口。')
    if category == 'bond_index':
        return dict(label='先核对跟踪指数', note='债券指数的期限、信用范围和跟踪误差不同，先确认指数与配置目标是否匹配。')
    if category != 'short_bond':
        return dict(label='债券方向需核对', note='中长期纯债的实际久期差异较大，未直接套用长债目标分配资金。')
    settings = state['settings']
    if not settings.get('exposure_targets_confirmed'):
        return dict(label='配置目标待确认', note='先确认短债目标，再结合持有期限及可接受回撤筛选。')
    exposure = state['exposure_allocation']
    target = exposure['total'] * settings.get('exposure_targets', {}).get('short_bond', 0) / 100
    current = exposure['values'].get('short_bond', 0)
    gap = max(0, target-current)
    return dict(label='短债方向有缺口' if gap > .01 else '短债已达目标', gap_cny=gap,
                note=f'已确认目标与现仓的差额约 ¥{gap:,.0f}；仅是配置差额，仍需预留生活及应急资金。')


def _window(value):
    if isinstance(value, bool) or str(value) not in ('1', '3', '5'):
        raise ValueError('请选择1年、3年或5年历史窗口')
    return int(value)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def _run_records(ranked, years):
    """Comparable immutable bases. Different peers/models never get arrows."""
    records = []
    for category in CATEGORIES:
        candidates = [f for f in ranked if f.get('category') == category]
        scored = [f for f in candidates if f.get('score') is not None]
        if not scored:
            continue
        record = dict(category=category, window_years=years,
                      as_of=max(f['metrics']['as_of'] for f in scored),
                      model_version=scored[0]['model_version'],
                      # Both the selected families and the actual peer denominator
                      # must agree. Ineligible/new families cannot silently change it.
                      universe_digest=_digest(dict(candidates=sorted(f['code'] for f in candidates),
                          peers=sorted(f['code'] for f in scored))),
                      ranks={f['code']: dict(rank=f['rank'], score=f['score']) for f in scored})
        record['fingerprint'] = _digest(record)
        records.append(record)
    return records


def _freeze_runs(store):
    import bond_fund_scoring
    with store.db() as db:
        candidates = _prepare(_cache_rows(db))
    # Comparisons, common dates and denominators are strictly category-local.
    # Limit the scorer's deep copies to one peer group at a time.
    groups = {key: [] for key in CATEGORIES}
    for fund in candidates:
        groups.setdefault(fund.get('category'), []).append(fund)
    # Only completed refreshes write history; opening the page never freezes a run.
    for years in (1, 3, 5):
        as_of = today()
        records = []
        for group in groups.values():
            if group:
                records.extend(_run_records(bond_fund_scoring.rank_funds(group, as_of=as_of, window_years=years), years))
        for record in records:
            with store.db() as db:
                db.execute('INSERT OR IGNORE INTO fund_discovery_runs(category,window_years,as_of,model_version,universe_digest,fingerprint,data,created_at) VALUES(?,?,?,?,?,?,?,?)',
                    (record['category'], years, record['as_of'], record['model_version'], record['universe_digest'],
                     record['fingerprint'], json.dumps(record, ensure_ascii=False), now()))


def _rank_changes(store, ranked, years):
    current = {r['category']: r for r in _run_records(ranked, years)}
    with store.db() as db:
        rows = db.execute('SELECT * FROM fund_discovery_runs WHERE window_years=? ORDER BY as_of DESC,id DESC', (years,)).fetchall()
    for fund in ranked:
        if fund.get('score') is None:
            continue
        record = current[fund['category']]
        # Compare with the preceding *data date*, avoiding intraday refresh noise.
        previous = next((json.loads(row['data']) for row in rows
                         if row['category'] == fund['category'] and row['as_of'] < record['as_of']), None)
        if previous is None:
            change = dict(status='new', delta=None, previous_date=None, reason='首次形成可比较历史，尚无上一数据日快照')
        elif previous['model_version'] != record['model_version'] or previous['universe_digest'] != record['universe_digest']:
            change = dict(status='incomparable', delta=None, previous_date=previous['as_of'], reason='模型版本或候选／合格同类样本变化，不计算名次升降')
        else:
            old = previous['ranks'].get(fund['code'])
            delta = old['rank']-fund['rank'] if old else None
            change = dict(status='new' if old is None else 'up' if delta > 0 else 'down' if delta < 0 else 'same',
                          delta=delta, previous_date=previous['as_of'], reason='相同类别、窗口、模型及样本，与上一数据日比较')
        fund['rank_change'] = change


def _sources(control, cached):
    nav_dates = [(f.get('nav_history') or [{}])[-1].get('date') for f in cached]
    sources = [dict(name='天天基金／东方财富 · 基金目录、档案与费率', url='https://fund.eastmoney.com/',
                    date=None, checked_at=control.get('updated_at'), coverage=f'{len(cached)}个已缓存份额', status='active' if cached else 'pending',
                    note='目录只选候选；细分类以各基金档案核验。经理姓名不等于任期已核验；规模及其报告日期单列。'),
               dict(name='天天基金 · 单位净值与每份现金分红', url='https://fundf10.eastmoney.com/',
                    date=max((x for x in nav_dates if x), default=None), coverage='各份额分别核验', status='active' if cached else 'pending',
                    note='由单位净值及明确现金分红构建再投资回报；折算、分红缺口或异常变动阻止评分。'),
               dict(name='中国债券信息网 · 债券收益率曲线', url=bond_market.SOURCE_URL,
                    date=control.get('market', {}).get('date'), status='active' if control.get('market', {}).get('available') else 'unavailable',
                    note='国债期限利差与AAA票据利差用于环境观察，不计入产品历史表现分。')]
    for source in _market_context(control).get('sources', []):
        sources.append({**source, 'name': source.get('name') or source.get('id'),
                        'url': source.get('source_url'), 'date': source.get('as_of')})
    return sources


def _reasons(fund):
    reasons = []
    for factor in sorted(fund.get('score_breakdown', []), key=lambda x: -(x.get('percentile') or 0)):
        if factor.get('percentile', 0) >= 50:
            reasons.append(f"{factor.get('label', factor['key'])}得分处于同类较高分位（{factor['percentile']:.0f}/100）")
    if fund.get('score') is not None and not reasons:
        reasons.append('已通过分类、完整窗口及同类样本核验；本样本中暂无占优因子')
    return reasons[:3]


def _market_context(control):
    # Freshness is evaluated at read time, rather than frozen on the fetch day.
    # Legacy third-party model outputs never pass through the production API.
    old = control.get('market_context', {})
    context = json.loads(json.dumps({k: old[k] for k in
        ('valuations', 'sources', 'updated_at', 'source_version', 'as_of', 'method', 'error') if k in old}))
    context['method'] = '使用中证原始PE日期样本，在本地独立计算估值分位。'
    own_source_ids = {'csi_000300', 'csi_000905', 'csi_000922', 'danjuan', 'lixinger'}
    context['sources'] = [s for s in context.get('sources', []) if s.get('id') in own_source_ids]
    for value in context.get('valuations', []):
        dt = value.get('as_of')
        if dt:
            try:
                age = (date.fromisoformat(today())-date.fromisoformat(dt)).days
                value['stale'] = value.get('stale', False) or age > 7
            except ValueError:
                value['stale'] = True
    for source in context.get('sources', []):
        if source.get('as_of') and source.get('status') in ('available', 'active', 'ready'):
            try:
                if (date.fromisoformat(today())-date.fromisoformat(source['as_of'])).days > 7:
                    source['status'] = 'stale'
            except ValueError:
                source['status'] = 'stale'
    return context


def summary(store, category=None, window_years=1):
    import bond_fund_scoring
    if category is not None and category not in CATEGORIES:
        raise ValueError('请选择支持的四类债基类别')
    years = _window(window_years)
    control = _read_state(store)
    cached = _cached(store)
    import fund_risk
    public_risks = fund_risk.public_profiles()
    for fund in cached:
        fund['risk_profile'] = fund_risk.select_profile(fund, public_risks)
    candidates = _prepare(cached)
    ranked = bond_fund_scoring.rank_funds(candidates, as_of=today(), window_years=years)
    _rank_changes(store, ranked, years)
    state = store.overview()
    with store.db() as db:
        watches = {r['symbol']: dict(r) for r in db.execute("SELECT id,symbol,active FROM watchlist WHERE provider='fund_nav' AND currency='CNY'")}
    held = {p.get('quote_symbol') or p.get('symbol') for p in state['positions'] if p.get('provider') == 'fund_nav' and p['currency'] == 'CNY'}
    items, pending = [], []
    for raw in ranked:
        if category and raw.get('category') != category:
            if raw.get('classification_verified') or raw.get('requested_category') != category:
                continue
        f = {k: v for k, v in raw.items() if k != 'nav_history'}
        f['nav_date'] = f.get('metrics', {}).get('as_of') or ((raw.get('nav_history') or [{}])[-1].get('date'))
        f['source_url'] = f.get('source_url') or f"https://fundf10.eastmoney.com/jbgk_{f['code']}.html"
        f['gaps'] = list(dict.fromkeys([*f.get('disclosures', []), *f.get('rank_issues', [])]))
        for text in ('实际久期、信用结构及杠杆需核验',):
            if text not in f['gaps']:
                f['gaps'].append(text)
        f['score_components'] = [dict(name=x.get('label', x.get('key')), weight=x.get('weight'),
                                      score=x.get('percentile'), value=x.get('value'), points=x.get('points'))
                                 for x in f.get('score_breakdown', [])]
        f['reasons'] = _reasons(f)
        for share in f.get('share_classes', []):
            share['watched'] = share['code'] in watches
        f['watched'] = f['code'] in watches
        f['watch_id'] = watches.get(f['code'], {}).get('id')
        f['fit'] = _fit(state, f.get('category'), f['code'] in held)
        (items if f.get('score') is not None else pending).append(f)
    items.sort(key=lambda f: (f.get('category', ''), f.get('rank') or 9999, f['code']))
    market = control.get('market', bond_market.unavailable())
    if market.get('date'):
        market['stale'] = (date.fromisoformat(today())-date.fromisoformat(market['date'])).days > 7
    progress = control.get('progress', {})
    running = getattr(store, 'fund_discovery_running', False)
    visible = items+pending
    verified = [f for f in visible if f.get('classification_verified') and f.get('category') in CATEGORIES and f.get('currency')=='CNY']
    complete = [f for f in verified if f.get('metrics', {}).get('window_complete')]
    # A comparison date belongs to an actually scored cohort. Pending or
    # observation-only products can carry newer NAVs with a different basis.
    periods = {}
    for fund in items:
        basis = fund['factor_basis']
        periods.setdefault(fund['category'], set()).add((basis['start'], basis['end']))
    category_windows = {}
    for key, ranges in periods.items():
        if len(ranges) == 1:
            start, end = next(iter(ranges))
            category_windows[key] = dict(start=start, end=end)
    cutoff_dates = {window['end'] for window in category_windows.values()}
    as_of = next(iter(cutoff_dates)) if len(cutoff_dates) == 1 and len(category_windows) == len(periods) else None
    scoped = [f for f in cached if not category or category in (f.get('category'), f.get('requested_category'))]
    update_errors = [f['fetch_error'] for f in scoped if f.get('fetch_error')]
    missing_ex_date_nav = sum('除息日缺少可核验净值' in error for error in update_errors)
    funnel = [dict(key='share_classes', label='份额合并', passed=len(visible), total=len(scoped),
                   note='相同基金A/C等份额合并，一个母基金一票；默认A份额。'),
              dict(key='classification', label='分类核验', passed=len(verified), total=len(visible), note='细类型与人民币币种核验；不能依据名称或低波动推定纯债。'),
              dict(key='history', label=f'完整{years}年窗口', passed=len(complete), total=len(verified), note='真实年限、样本数、缺口及分红逐项核验；不足不以全期替代。'),
              dict(key='peers', label='同类可评分', passed=len(items), total=len(complete), note='同类至少3个母基金且起止日一致；债券指数单列观察，不评分。')]
    method = {**METHOD, 'window_years': years, 'version': f'{bond_fund_scoring.METHOD["version"]}:{years}y',
              'scoring_rules': bond_fund_scoring.METHOD}
    method['category_weights'] = bond_fund_scoring.METHOD.get('category_weights', {})
    return dict(items=items, unranked=pending, categories=CATEGORIES, market=market, method=method,
                market_context=_market_context(control), funnel=funnel, sources=_sources(control, cached),
                window_years=years, as_of=as_of, model_version=method['version'],
                metadata=dict(model_version=method['version'], as_of=as_of, category_windows=category_windows, candidate_limit=POOL_PER_CATEGORY,
                    universe_method=f'默认每类别按代码选取前{POOL_PER_CATEGORY}个母基金组，并保留已补充代码；不是全市场排名。',
                    performance_basis='单位净值及已核验现金分红构成再投资总回报；主列为所选窗口累计回报；评分独立考虑年化收益或卡玛、最大回撤、波动、回撤持续天数及完整季度同类表现。'),
                coverage=dict(universe=control.get('universe', 0), candidates=len(items)+len(pending), ranked=len(items),
                              pending=len(pending), shares=len(cached), processed=progress.get('processed', 0), total=progress.get('total', 0)),
                data_quality=dict(missing_ex_date_nav=missing_ex_date_nav,
                                  other_refresh_errors=len(update_errors)-missing_ex_date_nav),
                fit={k: _fit(state, k) for k in CATEGORIES}, initialized=bool(control.get('enabled')), running=running,
                needs_refresh=(control.get('integration_version') != 'fund-research-v3'
                               or control.get('market_context', {}).get('source_version') != 'public-market-v3'),
                last_attempt_at=control.get('last_attempt_at'), updated_at=control.get('updated_at'), error=control.get('error', ''),
                progress=progress, schedule=refresh_policy.schedule_label('fund_screen')+' 正式净值公布有延迟时保留真实净值日。', next_run=refresh_policy.next_run(kind='fund_screen'))


def _refresh_inputs(store, category, code, fetcher):
    """Preserve catalog order and historical additions without retaining NAVs."""
    import bond_fund_data
    import fund_risk

    def descriptor(fund):
        return {k: fund[k] for k in ('code', 'category', 'requested_category', 'name') if k in fund}

    pool = {}
    if code:
        pool[code] = dict(code=code, requested_category=category)
    else:
        catalog = bond_fund_data.discover(fetcher)
        _state(store, universe=len(catalog))
        groups = {}
        for fund in sorted(catalog, key=lambda x: x['code']):
            cat = fund.get('category')
            if cat not in CATEGORIES or (category and cat != category):
                continue
            seen = groups.setdefault(cat, set())
            key = _family(fund)
            if key not in seen and len(seen) >= POOL_PER_CATEGORY:
                continue
            seen.add(key)
            pool[fund['code']] = descriptor(fund)

    public_risks = fund_risk.public_profiles()
    with store.db() as db:
        for fund in _cache_rows(db, code):
            ident = fund['code']
            if ident not in pool:
                if code or (category and category not in (fund.get('category'), fund.get('requested_category'))):
                    continue
                pool[ident] = descriptor(fund)
            pool[ident]['risk_profile'] = fund_risk.select_profile(fund, public_risks)
    return pool


def _save_result(store, initial, future, category):
    import fund_risk
    ident = initial['code']
    try:
        try:
            if future.cancelled():
                raise ValueError('基金资料更新已取消')
            fund = future.result()
        finally:
            # A worker exception retains its traceback, including this frame.
            # Break the reference back to the Future even on provider failure.
            del future
        if fund.get('code') != ident:
            raise ValueError('基金代码与返回档案不匹配')
        fund['requested_category'] = initial.get('category') or initial.get('requested_category')
        with store.db() as db:
            old = db.execute('SELECT data FROM fund_discovery_cache WHERE code=?', (ident,)).fetchone()
            previous = json.loads(old[0]) if old else {}
            old_history = previous.get('nav_history', [])
            if old and fund.get('risk_profile'):
                fund['risk_profile'] = fund_risk.retain(previous.get('risk_profile'), fund['risk_profile'])
            if old_history and (fund.get('history_error') or fund.get('history_issues') or not fund.get('nav_history')):
                raise ValueError(str(fund.get('history_error') or fund.get('history_issues') or '净值历史缺失，保留已有资料'))
            if old_history and max(x['date'] for x in fund['nav_history']) < max(x['date'] for x in old_history):
                raise ValueError('新净值历史早于已有记录，保留较新数据')
            db.execute('INSERT OR REPLACE INTO fund_discovery_cache VALUES(?,?,?,?)',
                       (ident, json.dumps(fund, ensure_ascii=False, allow_nan=False), now(), ''))
    except Exception as exc:
        message = str(exc)[:220] or '基金资料更新失败'
        with store.db() as db:
            old = db.execute('SELECT data FROM fund_discovery_cache WHERE code=?', (ident,)).fetchone()
            base = old[0] if old else json.dumps(dict(code=ident, name=initial.get('name', ident), category=initial.get('category', 'unknown'),
                requested_category=initial.get('requested_category') or category, classification_verified=False, currency='CNY', nav_history=[]), ensure_ascii=False)
            db.execute('INSERT OR REPLACE INTO fund_discovery_cache VALUES(?,?,?,?)', (ident, base, now(), message))
        return f'{ident}：{message}'


def _refresh_pool(store, pool, category, fetcher):
    import bond_fund_data
    errors = []
    completed = SimpleQueue()
    pending = {}
    sources = iter(pool.values())
    _state(store, progress=dict(processed=0, total=len(pool)))
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as executor:
        try:
            for processed in range(1, len(pool) + 1):
                # Only replace a task after its result has been persisted and
                # released. Callbacks also report futures cancelled before start.
                while len(pending) < FETCH_WORKERS:
                    initial = next(sources, None)
                    if initial is None:
                        break
                    future = executor.submit(bond_fund_data.fetch_fund, initial['code'], fetcher,
                                             risk_profile=initial.get('risk_profile'))
                    pending[future] = initial
                    future.add_done_callback(completed.put)
                future = completed.get()
                error = _save_result(store, pending.pop(future), future, category)
                del future
                if error and len(errors) < 5:
                    errors.append(error)
                _state(store, progress=dict(processed=processed, total=len(pool)))
        finally:
            for future in pending:
                future.cancel()
    return errors


class _ScreenLane:
    """One fund batch per process, with one turn reserved for a missed automatic run."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = False
        self.next_store = None
        self.expires = 0

    def take(self, store, scheduled):
        with self.lock:
            if store.fund_discovery_lock.locked():
                return False
            now = time.monotonic()
            first = self.next_store() if self.next_store and now < self.expires else None
            if self.active or (first is not None and (first is not store or not scheduled)):
                if scheduled and (first is None or first is store):
                    # Renew on a missed tick. Forget a disabled tenant after two 60s ticks.
                    self.next_store = weakref.ref(store)
                    self.expires = now + 2 * 60
                return False
            if not store.fund_discovery_lock.acquire(blocking=False):
                return False
            self.next_store = None
            self.active = True
            store.fund_discovery_running = True
            return True

    def finish(self, store):
        with self.lock:
            store.fund_discovery_running = False
            if store.fund_discovery_lock.locked():
                store.fund_discovery_lock.release()
            self.active = False


_lane = _ScreenLane()
# Only the scheduling thread can pass its reservation to start_refresh(store).
# A concurrent HTTP call, even for that same store, must request its own turn.
_scheduled = threading.local()


class _Launch:
    """A worker may begin only after both Thread.start and the claim write succeed."""
    def __init__(self, store):
        self.store = store
        self.ready = threading.Event()
        self.started = self.committed = False

    def start(self, args):
        def work():
            self.ready.wait()
            if self.committed:
                try:
                    _run(self.store, *args)
                finally:
                    _lane.finish(self.store)
        threading.Thread(target=work, name='fund-screen', daemon=True).start()
        self.started = True


@contextmanager
def _admit(store, scheduled=False):
    launch = _Launch(store)
    if not _lane.take(store, scheduled):
        yield None
        return
    try:
        yield launch
        launch.committed = launch.started
    finally:
        if not launch.committed:
            _lane.finish(store)
        launch.ready.set()


def _run(store, category=None, code=None, fetcher=None):
    import bond_fund_data
    fetcher = fetcher or bond_fund_data.fetch_text
    try:
        _state(store, enabled=True, last_attempt_at=now(), error='', progress=dict(processed=0, total=0))
        try:
            market = bond_market.parse_curve(fetcher(bond_market.SOURCE_URL), today())
            _state(store, market=market)
        except Exception as exc:
            market = _read_state(store).get('market', bond_market.unavailable())
            _state(store, market={**market, 'error': str(exc)[:180]})
        previous_context = _market_context(_read_state(store))
        # Public raw index data are shared within this tenant's research
        # cache and checked at most daily, including when adding one fund code.
        if (str(previous_context.get('updated_at', ''))[:10] != today()
                or previous_context.get('source_version') != 'public-market-v3'):
            try:
                import market_sources
                _state(store, market_context=market_sources.refresh(previous_context, fetcher=fetcher, as_of=today()))
            except Exception as exc:
                _state(store, market_context={**previous_context, 'error': str(exc)[:180]})
        pool = _refresh_inputs(store, category, code, fetcher)
        errors = _refresh_pool(store, pool, category, fetcher)
        del pool
        _state(store, updated_at=now(), error='；'.join(errors))
        _freeze_runs(store)
        if category is None and code is None:
            _state(store, integration_version='fund-research-v3')
    except Exception as exc:
        _state(store, error='候选目录更新失败，保留已有资料：' + str(exc)[:220])


def start_refresh(store, data=None, fetcher=None, background=True):
    data = data or {}
    category, code = data.get('category'), data.get('code')
    if category is not None and category not in CATEGORIES:
        raise ValueError('债基类别无效')
    if code is not None and (not isinstance(code, str) or not re.fullmatch(r'\d{6}', code)):
        raise ValueError('请输入六位场外基金份额代码')
    args = category, code, fetcher
    scheduled = getattr(_scheduled, 'launch', None)
    if scheduled is not None and scheduled.store is store:
        scheduled.start(args)
    else:
        with _admit(store) as launch:
            if launch is None:
                if store.fund_discovery_running or store.fund_discovery_lock.locked():
                    return dict(ok=True, running=True, message='债基资料更新中，请稍候')
                return dict(ok=False, running=False, message='债基筛选繁忙，请稍后重试')
            attempt = refresh_policy.attempt(datetime.now(refresh_policy.TZ), 'fund_screen')
            if background:
                launch.start(args)
            if attempt:
                _state(store, attempt=attempt)
            if not background:
                _run(store, *args)
    return dict(ok=True, running=getattr(store, 'fund_discovery_running', False), message='债基公开资料更新中')


def add_watch(store, data):
    code = data.get('code')
    years = _window(data.get('window', 1))
    if not isinstance(code, str) or not re.fullmatch(r'\d{6}', code):
        raise ValueError('基金份额代码无效')
    fund = next((f for f in _cached(store) if f['code'] == code), None)
    if not fund or not fund.get('classification_verified') or fund.get('category') not in CATEGORIES:
        raise ValueError('请先取得并核验该份额的债基档案')
    with store.lock:
        with store.db() as db:
            existing = db.execute("SELECT id,active FROM watchlist WHERE symbol=? AND currency='CNY' AND provider='fund_nav'", (code,)).fetchone()
        if existing:
            return dict(id=existing['id'], already_exists=True, archived=not bool(existing['active']))
        ranking = summary(store, window_years=years)
        selected = next((f for f in ranking['items']+ranking['unranked'] if f['code'] == code or any(s['code'] == code for s in f.get('share_classes', []))), {})
        score = selected.get('score')
        note = f"债基榜单观察 · {CATEGORIES[fund['category']]} · 近{years}年 · {today()}；" + (f'所示代表份额历史表现分 {score:.1f}，仅供粗筛。' if score is not None else '观察资料，暂不评分。')
        if fund['category'] == 'fixed_plus':
            note += '固收＋可能含股票／转债，实际买入前核对风险敞口。'
        snapshot = dict(code=code, category=fund['category'], metrics=selected.get('metrics', {}),
                        representative_code=selected.get('code'), score=score, rank=selected.get('rank'),
                        peer_count=selected.get('peer_count'), source_url=fund.get('source_url'), gaps=selected.get('gaps', []),
                        market_date=ranking['market'].get('date'), method=ranking['method'],
                        window_years=years, as_of=selected.get('metrics', {}).get('as_of') or selected.get('nav_date'), model_version=ranking['model_version'],
                        factor_basis=selected.get('factor_basis'), screening_metadata=fund.get('screening_metadata'),
                        eligibility=selected.get('eligibility'), share_classes=selected.get('share_classes'))
        with store.db() as db:
            ident = store.tools.save_watch(dict(name=fund['name'], symbol=code, currency='CNY', provider='fund_nav',
                asset_class='short_bond' if fund['category']=='short_bond' else 'bond', strategy='active', region='CN',
                investment_style='other', issuer=fund.get('management_company') or '', note=note), db=db)
            db.execute('INSERT INTO fund_discovery_selections VALUES(?,?,?,?,?)', (ident, code, fund['category'], now(), json.dumps(snapshot, ensure_ascii=False)))
            # This is the selected share's own formal NAV, never the A/C group's
            # representative NAV. It seeds research quotes, not position values.
            if fund.get('nav_history') and not fund.get('fetch_error'):
                last = max(fund['nav_history'], key=lambda x: x['date'])
                if last['date'] <= today():
                    old = db.execute("SELECT data FROM market_profiles WHERE provider='fund_nav' AND symbol=? AND currency='CNY'", (code,)).fetchone()
                    if not old or json.loads(old[0]).get('quote_date', '') <= last['date']:
                        profile = dict(price=last['nav'], quote_date=last['date'], source=fund.get('source', '天天基金 · 已公布单位净值'), ttm_dividend=None)
                        db.execute('INSERT OR REPLACE INTO market_profiles VALUES(?,?,?,?,?,?)', ('fund_nav', code, 'CNY', json.dumps(profile, ensure_ascii=False), now(), ''))
    return dict(id=ident, already_exists=False)


def enrich_watches(store, watches):
    if not any(w['provider']=='fund_nav' and w['asset_class'] in ('short_bond','bond') for w in watches):
        return watches
    with store.db() as db:
        selections = {r['watch_id']: json.loads(r['data']) for r in db.execute('SELECT * FROM fund_discovery_selections')}
    years_by_watch = {w['id']: _window(selections.get(w['id'], {}).get('window_years', 1)) for w in watches}
    by_window = {}
    for years in set(years_by_watch.values()):
        ranking = summary(store, window_years=years)
        by_code = {}
        for fund in ranking['items']+ranking['unranked']:
            for share in fund.get('share_classes', []) or [fund]:
                by_code[share['code']] = {**fund, 'representative_code': fund['code']}
        by_window[years] = by_code
    for w in watches:
        if w['provider']=='fund_nav' and w['asset_class'] in ('short_bond','bond'):
            w['fund_discovery'] = by_window[years_by_watch[w['id']]].get(w['symbol'])
            w['screening_snapshot'] = selections.get(w['id'])
    return watches


def due(store, at=None):
    from connectors import TZ
    at = (at or datetime.now(TZ)).astimezone(TZ)
    slot = refresh_policy.slot(at,'fund_screen')
    if slot is None or getattr(store, 'fund_discovery_running', False):
        return False
    control = _read_state(store)
    if control.get('enabled') is False:
        return False
    with store.db() as db:
        if not store.get_settings(db).get('auto_sync'):
            return False
    attempt = at.date().isoformat()+'/'+slot
    if control.get('attempt') == attempt and control.get('cadence_version')==refresh_policy.VERSION:
        return False
    with _admit(store, scheduled=True) as launch:
        if launch is None:
            return False
        # Recheck after admission in case another tick or a manual request won the race.
        current = _read_state(store)
        if current.get('enabled') is False or (
                current.get('attempt') == attempt and current.get('cadence_version') == refresh_policy.VERSION):
            return False
        _scheduled.launch = launch
        try:
            start_refresh(store)
        finally:
            del _scheduled.launch
        _state(store, enabled=True, attempt=attempt, cadence_version=refresh_policy.VERSION)
    return True
