"""Describe the sources of the evidence actually used by stock research.

Transport attempts explain failures, but cannot change the date or owner of a
retained observation. Reading this module never fetches data or touches a Store.
"""
from datetime import date, datetime, timedelta, timezone
import math
import re
from urllib.parse import urlsplit

LABELS = {'history': '已收盘调整日线', 'company': '公司资料与估值',
          'financials': '财务报表', 'events': '公开资讯与公告'}
ALIASES = {'history': 'history', 'price': 'history', '历史日线与现金事件': 'history',
           'raw_history': 'history',
           'company': 'company', 'profile': 'company', '公司资料': 'company',
           'financials': 'financials', 'financial': 'financials', 'annual': 'financials',
           '年度财报': 'financials', '年度财务报表': 'financials',
           'events': 'events', 'news': 'events', 'announcements': 'events', '资讯': 'events'}
AMOUNTS = ('revenue', 'net_income', 'operating_income', 'operating_cash_flow', 'capital_expenditure')
SUCCESS = {'available', 'success', 'ok', 'cached', 'partial'}
FAILURE = {'failed', 'blocked', 'error', 'missing'}


def _now():
    return datetime.now(timezone(timedelta(hours=8)))


def _text(value, limit=600):
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}(?:T.*)?', value):
        return None
    try:
        if len(value) > 10:
            datetime.fromisoformat(value.replace('Z', '+00:00'))
        result = date.fromisoformat(value[:10])
        return result.isoformat() if result <= _now().date() else None
    except ValueError:
        return None


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        result = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None or result.utcoffset() is None or result > _now():
            return None
        return result.isoformat(timespec='seconds')
    except (ValueError, TypeError, OverflowError):
        return None


def _url(value):
    if not isinstance(value, str) or len(value) > 3000 or any(ord(c) <= 32 for c in value):
        return None
    try:
        result = urlsplit(value)
        if result.scheme != 'https' or not result.hostname or result.username or result.password:
            return None
        if result.port is not None and not 0 < result.port <= 65535:
            return None
        return value
    except (ValueError, TypeError):
        return None


def _rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _module(value):
    return ALIASES.get(value) if isinstance(value, str) else None


def _error_module(message):
    if any(word in message for word in ('年度报表', '年度财报', '财务报表', '业绩与现金流')):
        return ('financials',)
    if any(word in message for word in ('调整日线', '历史日线', '历史价格')):
        return ('history',)
    if any(word in message for word in ('公司档案', '公司简介', '公司资料')):
        return ('company', 'financials') if '财报' in message else ('company',)
    if any(word in message for word in ('公开新闻', '公开报道', '公开资讯', '公告接口')):
        return ('events',)
    return ()


def _blocked(text):
    return any(part in text.casefold() for part in ('403', 'forbidden', '401', 'unauthorized', '权限', '拒绝访问'))


def build(research, *, price, financials, company, events):
    research = research if isinstance(research, dict) else {}
    price = price if isinstance(price, dict) else {}
    financials = financials if isinstance(financials, dict) else {}
    company = company if isinstance(company, dict) else {}
    result = []
    attempts = {key: [] for key in LABELS}
    provenance = {key: [] for key in LABELS}
    diagnostics = {key: [] for key in LABELS}

    def diagnostic(key, message):
        message = _text(message)
        if message and message not in diagnostics[key]:
            diagnostics[key].append(message)

    for raw in _rows(research.get('source_attempts')):
        key = _module(raw.get('module') or raw.get('key'))
        if not key:
            continue
        attempt = dict(status=_text(raw.get('status')) or 'failed',
                       source=_text(raw.get('provider') or raw.get('source')),
                       source_url=_url(raw.get('source_url') or raw.get('url')),
                       as_of=_day(raw.get('data_as_of') or raw.get('as_of') or raw.get('date')),
                       fetched_at=_time(raw.get('fetched_at')), via=_text(raw.get('via')),
                       evidence_urls=[url for value in raw.get('evidence_urls', [])[:100] if (url := _url(value))]
                           if isinstance(raw.get('evidence_urls'), list) else [],
                       reason=_text(raw.get('reason')), detail=_text(raw.get('detail') or raw.get('error')))
        if raw.get('fetched_at') is not None and not attempt['fetched_at']:
            diagnostic(key, '来源尝试的采集时间未知、未带时区或在未来，未作为数据更新时间。')
        if raw.get('data_as_of') is not None and not attempt['as_of']:
            diagnostic(key, '来源尝试的数据日期无效或在未来，未作为使用日期。')
        if attempt['status'] in FAILURE:
            message = attempt['detail'] or attempt['reason'] or '请求失败，未取得有效资料'
            diagnostic(key, (attempt['source']+'：' if attempt['source'] else '')+message)
        elif attempt['status'] in ('partial', 'not_supported', 'unavailable') and attempt['detail']:
            diagnostic(key, (attempt['source']+'：' if attempt['source'] else '')+attempt['detail'])
        attempts[key].append(attempt)
    for raw in _rows(research.get('data_provenance')):
        key = _module(raw.get('module') or raw.get('key'))
        if not key:
            continue
        item = dict(source_url=_url(raw.get('original_url') or raw.get('source_url')),
                    as_of=_day(raw.get('data_as_of') or raw.get('as_of') or raw.get('date')),
                    fetched_at=_time(raw.get('fetched_at')))
        if raw.get('fetched_at') is not None and not item['fetched_at']:
            diagnostic(key, '公共原始资料的采集时间无效，未重新标记为本次时间。')
        provenance[key].append(item)
    for message in research.get('errors') if isinstance(research.get('errors'), list) else []:
        if not isinstance(message, str):
            continue
        for key in _error_module(message):
            diagnostic(key, message)
    if _text(research.get('_error')):
        for key in LABELS:
            diagnostic(key, '本次研究更新失败，使用证据仍按其原日期核对：'+research['_error'])

    def finish(key, *, present, source=None, source_url=None, as_of=None,
               partial_reason=None, stale_days=None, force_error=None, own_fetched=None,
               components=None, components_complete=True):
        source = _text(source)
        source_url = _url(source_url)
        original_date = as_of
        as_of = _day(as_of)
        if original_date is not None and as_of is None:
            diagnostic(key, '实际使用资料的日期缺失、无效或在未来，未改用抓取时间代替。')
        failed = [a for a in attempts[key] if a['status'] in FAILURE]
        matched = [a for a in attempts[key] if a['status'] in SUCCESS
                   and as_of and a['as_of'] == as_of and source_url
                   and (a['source_url'] == source_url or key == 'events' and source_url in a['evidence_urls'])]
        current = matched[-1] if matched else None
        fetched = _time(own_fetched)
        via = None
        source_links = []
        fetched_basis = 'source_record' if fetched else None
        if current:
            fetched = fetched or current['fetched_at']
            via = current['via']
            source = source or current['source']
            if key == 'events' and current['source_url'] != source_url:
                diagnostic(key, '检索渠道：'+(current['source'] or '公开索引')+'；原报道发布者及链接分别保留。')
        elif present:
            # A provenance timestamp lacking its own data date cannot certify
            # which retained report/bar version was selected after a merge.
            confirmed = [p for p in provenance[key] if source_url and p['source_url'] == source_url
                         and as_of and p['as_of'] == as_of]
            if confirmed:
                fetched = fetched or confirmed[-1]['fetched_at']
                via = 'public_cache'
            elif any(p['source_url'] == source_url for p in provenance[key]) and source_url:
                via = 'public_cache'
                diagnostic(key, '存在公共原始缓存记录，但未取得对应数据日的采集时间证明；不使用本次请求时间补齐。')
        if own_fetched is not None and not _time(own_fetched):
            diagnostic(key, '实际资料的采集时间无效，保留为未知。')
        if components:
            component_matches=[]
            for item in components:
                matches=[a for a in attempts[key] if a['status'] in SUCCESS and as_of
                         and a['as_of']==as_of and a['source_url']==item['source_url']]
                matching=matches[-1] if matches else None
                component_matches.append(matching)
                recorded=_time(item.get('fetched_at')) or (matching['fetched_at'] if matching else None)
                source_links.append(dict(source=item['source'], source_url=item['source_url'], as_of=as_of,
                    fetched_at=recorded, via=matching['via'] if matching else None,
                    status='available' if matching else 'cached', fields=item.get('fields',[])))
            # An aggregate clock is only meaningful when every used component
            # is attributable to this result's successful same-period records.
            # Otherwise keep per-source clocks, without redating retained cells.
            if components_complete and all(component_matches):
                current={'via':'public_cache' if all(a['via'] in ('public_cache','cache','local_cache')
                                                   for a in component_matches) else 'direct'}
                via=current['via']
                clocks=[item['fetched_at'] for item in source_links]
                fetched=max(clocks,key=lambda value:datetime.fromisoformat(value)) if all(clocks) else None
                fetched_basis='latest_recorded_source_time' if fetched and len(source_links)>1 else 'source_record' if fetched else None
            else:
                current=None;fetched=None;fetched_basis=None
                via='public_cache' if all(item['via']=='public_cache' for item in source_links) else None
        if force_error:
            status, reason = 'error', force_error
        elif present:
            old = as_of and stale_days is not None and (_now().date()-date.fromisoformat(as_of)).days > stale_days
            if old:
                status, reason = 'stale', '已保留资料的数据日期偏旧，不能以本次抓取时间视为更新。'
            elif partial_reason or not as_of or not source or not source_url:
                status, reason = 'partial', partial_reason or '资料已有部分内容，但来源、数据日期或原文链接仍待核对。'
            elif not current or current['via'] in ('public_cache', 'cache', 'local_cache'):
                status, reason = 'cached', '使用已保留或已核验的原始缓存，数据日期与采集时间分别保留。'
            else:
                status, reason = 'available', '已取得此模块资料，按实际来源与数据日期展示。'
            if failed:
                diagnostic(key, '其他来源或本次尝试失败，不覆盖当前已使用资料的来源与日期。')
        else:
            blocked = [a for a in failed if a['status'] == 'blocked' or _blocked((a['detail'] or '')+' '+(a['reason'] or ''))]
            legacy_blocked = any(_blocked(d) for d in diagnostics[key])
            if blocked or legacy_blocked:
                status, reason = 'blocked', '已尝试的公开接口拒绝访问或需要权限，尚未取得可用资料。'
            elif failed:
                status, reason = 'error', '来源获取或内容校验失败，尚无可用资料。'
            elif any(a['status'] == 'not_attempted' for a in attempts[key]):
                status, reason = 'missing', next((a['reason'] for a in attempts[key] if a['reason']), '此证券不适用该资料模块。')
            elif attempts[key]:
                status, reason = 'missing', '来源有响应，但没有可展示且通过核验的此模块资料。'
            else:
                status, reason = 'pending', '尚未取得此模块资料及可核对的来源记录。'
            attempted = next((a for a in reversed(attempts[key]) if a['source'] or a['source_url']), None)
            if attempted:
                source = source or attempted['source']
                source_url = source_url or attempted['source_url']
            else:
                source = source or _text(research.get('source'))
                source_url = source_url or _url(research.get('source_url'))
            fetched, via, as_of = None, None, None
            fetched_basis=None
        if fetched and not fetched_basis:
            fetched_basis='source_record'
        if not source_links and source_url:
            source_links=[dict(source=source,source_url=source_url,as_of=as_of,fetched_at=fetched,via=via,fields=[])]
        result.append(dict(key=key, label=LABELS[key], status=status, source=source, source_url=source_url,
                           as_of=as_of, fetched_at=fetched, fetched_at_basis=fetched_basis, via=via,
                           source_links=source_links, reason=reason, diagnostics=diagnostics[key]))

    history = _rows(price.get('history')) if 'history' in price else _rows(research.get('history'))
    history = [r for r in history if _day(r.get('date')) and (_number(r.get('close', r.get('adjusted_close'))) or 0) > 0]
    history_date = price.get('history_date') or max((r['date'] for r in history), default=None)
    meta = research.get('history_meta') if isinstance(research.get('history_meta'), dict) else {}
    raw_only = not history and bool(price.get('raw_history'))
    if raw_only:
        meta = research.get('raw_history_meta') or {}
        history_date = price.get('raw_history_date')
    meta_matches = _day(meta.get('as_of')) == _day(history_date)
    finish('history', present=bool(history) or raw_only, as_of=history_date, stale_days=7,
           source=(meta.get('source') if meta_matches else None) or research.get('source'),
           source_url=(meta.get('source_url') if meta_matches else None) or research.get('history_source_url'),
           own_fetched=meta.get('fetched_at') if meta_matches else None,
           partial_reason='仅取得未复权日线，调整回报和回撤仍待完整资料。' if raw_only else None,
           force_error=(_text(price.get('error')) or '调整日线存在冲突，未用于走势计算。') if price.get('quality') == 'conflict' else None)

    company_present = any(_text(company.get(k)) for k in ('name', 'sector', 'industry', 'description', 'business', 'website'))
    metrics = company.get('metrics') if isinstance(company.get('metrics'), dict) else {}
    company_present = company_present or any(isinstance(v, dict) and _number(v.get('value')) is not None for v in metrics.values())
    finish('company', present=company_present, source=company.get('source'), source_url=company.get('source_url'),
           as_of=company.get('as_of'), own_fetched=company.get('fetched_at'),
           partial_reason='仅取得证券名称等身份资料，公司行业、业务及完整档案仍待取得。' if company.get('identity_only') else None)

    for report in _rows(financials.get('reports')):
        if report.get('period_end') is not None and not _day(report.get('period_end')):
            diagnostic('financials', '报表报告期无效或在未来，未作为当前财务证据。')
    reports = [r for r in _rows(financials.get('reports')) if _day(r.get('period_end'))
               and any(_number(r.get(k)) is not None for k in AMOUNTS)]
    latest = max(reports, key=lambda r: r['period_end'], default={})
    source, link = latest.get('source') or financials.get('source'), latest.get('source_url') or financials.get('source_url')
    field_sources, field_links, components = [], [], []
    field_evidence = latest.get('field_evidence')
    unowned = False
    if isinstance(field_evidence, dict):
        for field in AMOUNTS:
            if _number(latest.get(field)) is None:
                continue
            owner = field_evidence.get(field)
            if not isinstance(owner, dict):
                diagnostic('financials', field+'的原始来源缺失，不能继承其他字段的较新来源。')
                unowned = True
                continue
            if (_number(owner.get('value')) != _number(latest[field])
                    or _day(owner.get('period_end')) != _day(latest.get('period_end'))
                    or owner.get('currency') != latest.get('currency')
                    or owner.get('unit') != latest.get('unit')):
                diagnostic('financials', field+'的原始证据与报表金额或期间口径冲突，来源尚不能确认。')
                unowned = True
                continue
            provider, url = _text(owner.get('source')), _url(owner.get('source_url'))
            if not provider or not url:
                unowned = True
            if provider and provider not in field_sources:
                field_sources.append(provider)
            if url and url not in field_links:
                field_links.append(url)
            if provider and url:
                component=next((item for item in components if item['source']==provider and item['source_url']==url),None)
                if component is None:
                    component=dict(source=provider,source_url=url,fields=[],fetched_at=owner.get('fetched_at'))
                    components.append(component)
                component['fields'].append(field)
        if field_sources:
            source = '；'.join(field_sources)
        if field_links:
            link = field_links[0] if len(field_sources) <= 1 else None
        if len(field_sources) > 1 or len(field_links) > 1:
            diagnostic('financials', '当前报告含多个原始来源，各字段仍按自己的证据记录，不使用最新来源统称全部金额。')
            for provider in field_sources:
                diagnostic('financials', '报表字段来源：'+provider)
        if unowned:
            source = '部分字段：'+'；'.join(field_sources) if field_sources else None
            link = None
    partial_financial = None
    if len(field_sources)>1:
        partial_financial='报表字段来自不同提供者，分别保留原来源；整体口径仍需核对。'
    if latest and not all(_number(latest.get(k)) is not None for k in ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure')):
        partial_financial = '已取得部分报表金额，经营现金流、资本支出或其他必要字段仍有缺口。'
    if latest and latest.get('unit') != 'currency_units':
        partial_financial = '报表金额单位尚未明确，不能直接按元或亿元核算。'
    finish('financials', present=bool(latest), source=source, source_url=link,
           as_of=latest.get('period_end'), own_fetched=latest.get('fetched_at'), stale_days=550,
           partial_reason=partial_financial,components=components,
           components_complete=not unowned and len(field_sources)<=1)

    used_events = _rows(events)
    dated = [e for e in used_events if _day(e.get('date') or e.get('published_at'))]
    substantive = [e for e in dated if e.get('kind') in ('news', 'announcement', 'company_announcement', 'official_announcement', 'filing')]
    picked = max(substantive or dated, key=lambda e: (e.get('date') or e.get('published_at'))[:10], default={})
    owner = picked or (used_events[0] if used_events else {})
    partial_events = None
    if used_events and not substantive:
        partial_events = '目前只有财报日历或公告索引，原文及具体事件事实仍待核验。'
    elif substantive and all(e.get('original_verified') is False for e in substantive):
        partial_events = '已取得公告元数据与原文入口，原文内容及具体事实尚未逐项核验。'
    finish('events', present=bool(used_events), source=owner.get('source'),
           source_url=owner.get('source_url') or owner.get('url'), as_of=owner.get('date') or owner.get('published_at'),
           own_fetched=owner.get('fetched_at'), stale_days=30 if substantive else None,
           partial_reason=partial_events)
    return result
