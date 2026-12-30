"""Pure comparisons of explicitly comparable financial evidence.

No fetching, forecasting, sentiment classification or investment verdicts.
Amounts remain in the statements' original currency, independently of quotes.
"""
from datetime import date, datetime
import math
import re

from stock_financial_review import _cash_applicability, _day, _number, _url

VERSION = 'earnings-changes-v1'
METRICS = (('revenue', '营业收入'), ('net_income', '净利润'),
           ('operating_cash_flow', '经营活动现金流'))
PERIODS = {'annual': 'annual', 'quarter': 'quarter', 'quarterly': 'quarter',
           'half': 'half_year', 'half_year': 'half_year', 'semiannual': 'half_year',
           'ytd': 'year_to_date', 'year_to_date': 'year_to_date'}
PROOF = ('currency', 'unit', 'source', 'scope')


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _known(value):
    text = _text(value)
    return bool(text and text.casefold() not in {'unknown', 'n/a', 'na', 'none', 'null', '-', '—',
                '未知', '待核实', '待核验', '未分类', '未核验'})


def _kind(value):
    return PERIODS.get(value) if isinstance(value, str) else None


def _at(value):
    at = value.date() if isinstance(value, datetime) else value if isinstance(value, date) else _day(value) if value else date.today()
    if at is None:
        raise ValueError('业绩变化核验日期无效')
    return at


def _financials(research):
    value = research.get('financials') if isinstance(research, dict) else None
    return value if isinstance(value, dict) else {}


def _period(row):
    return dict(period_type=_kind(row.get('period_type')),
                period_start=_text(row.get('period_start')), period_end=_text(row.get('period_end')),
                published_at=_text(row.get('published_at')), currency=_text(row.get('currency')),
                unit=_text(row.get('unit')), scope=_text(row.get('scope')),
                net_income_definition=_text(row.get('net_income_definition')))


def _valid_period(row, at):
    kind = _kind(row.get('period_type'))
    start, end, published = (_day(row.get(k)) for k in ('period_start', 'period_end', 'published_at'))
    if not kind or not end or end > at:
        return False, '报告类型或报告期末无效，不能用于业绩变化计算。'
    if row.get('published_at') is not None and (not published or published < end or published > at):
        return False, '披露日期与报告期或核验日期冲突，暂停比较。'
    if row.get('period_start') is not None:
        days = (end-start).days if start else -1
        limits = {'annual': (360, 371), 'quarter': (75, 101),
                  'half_year': (170, 195), 'year_to_date': (75, 371)}
        lo, hi = limits[kind]
        if not lo <= days <= hi:
            return False, '报告起止日与已标明的期间类型冲突，暂停比较。'
    return True, None


def _rows(research, at, gaps):
    financials = _financials(research)
    raw = financials.get('reports')
    raw = raw if isinstance(raw, (list, tuple)) else []
    groups, conflict, latest_seen = {}, False, {}
    for row in raw:
        if not isinstance(row, dict):
            gaps.append('财报记录结构无效，未把它当作可比数据。')
            continue
        kind, end = _kind(row.get('period_type')), _day(row.get('period_end'))
        if kind:
            latest_seen[kind] = max(latest_seen.get(kind, date.min), end or date.max)
        valid, reason = _valid_period(row, at)
        if not valid:
            gaps.append(reason)
            conflict = True
            continue
        key = (PERIODS[row['period_type']], row['period_end'])
        groups.setdefault(key, []).append(row)
    rows = []
    for key, values in groups.items():
        if len(values) != 1:
            gaps.append(key[1]+'同报告类型存在重复记录，先核对修订版本，不选择其中一条计算。')
            conflict = True
            continue
        rows.append(values[0])
    # An invalid or duplicated latest record must not silently turn an older
    # report into the current period and generate an apparently fresh comparison.
    usable_latest = {}
    for row in rows:
        kind = PERIODS[row['period_type']]
        usable_latest[kind] = max(usable_latest.get(kind, date.min), _day(row['period_end']))
    blocked = {kind for kind, end in latest_seen.items() if usable_latest.get(kind) != end}
    rows = [row for row in rows if PERIODS[row['period_type']] not in blocked]
    return sorted(rows, key=lambda r: r['period_end'], reverse=True), financials, conflict


def _observation(row, field, financials, at):
    value = _number(row.get(field))
    if value is None:
        return None, '缺少有限的'+dict(METRICS).get(field, field)+'原始金额。'
    evidence = row.get('field_evidence')
    if evidence is not None:
        if not isinstance(evidence, dict) or not isinstance(evidence.get(field), dict):
            return None, '指标缺少各自的原始证据，未继承其他字段的较新元数据。'
        owner = evidence[field]
        if _number(owner.get('value')) != value:
            return None, '指标原始证据的金额与报表不一致。'
        proof_keys = ('period_start', 'period_end', 'currency', 'unit', 'scope')
        if field == 'net_income':
            proof_keys += ('net_income_definition',)
        for key in proof_keys:
            if row.get(key) is not None and owner.get(key) != row[key]:
                return None, '指标原始证据的期间、币种或会计口径与报表不一致。'
        if _kind(owner.get('period_type')) != _kind(row.get('period_type')):
            return None, '指标原始证据的报告类型与报表不一致。'
    else:
        owner = dict(row, value=value,
                     source=row.get('source') or financials.get('source'),
                     source_url=row.get('source_url') or financials.get('source_url'))
    start, end, published = (_day(owner.get(k)) for k in ('period_start', 'period_end', 'published_at'))
    if not start or not end or start > end:
        return None, '完整报告起止日未取得，不推断季度、累计期间或同比口径。'
    if owner.get('published_at') is not None and (not published or published < end or published > at):
        return None, '指标原始证据披露日期冲突。'
    if owner.get('unit') != 'currency_units' or not re.fullmatch(r'[A-Z]{3}', str(owner.get('currency', ''))):
        return None, '原币金额单位或财报币种未明确。'
    if not all(_known(owner.get(k)) for k in ('source', 'scope')):
        return None, '来源或会计范围未明确，暂停跨期比较。'
    if field == 'net_income' and not _known(owner.get('net_income_definition')):
        return None, '净利润具体定义未明确，暂停净利润及净利率跨期比较。'
    if not _url(owner.get('source_url')):
        return None, '指标缺少有效原文来源链接。'
    clean = {key: owner.get(key) for key in ('period_start', 'period_end', 'published_at',
             'currency', 'unit', 'scope', 'net_income_definition', 'source', 'source_url')}
    clean.update(value=value, period_type=_kind(owner.get('period_type')),
                 published_at=published.isoformat() if published else None)
    return clean, None


def _same_basis(a, b, *, net_income=False):
    keys = PROOF + (('net_income_definition',) if net_income else ())
    return all(a.get(key) == b.get(key) for key in keys)


def _year_before(day):
    try:
        return day.replace(year=day.year-1)
    except ValueError:
        return day.replace(year=day.year-1, day=28)


def _yoy_period(current, prior):
    if _kind(current.get('period_type')) != _kind(prior.get('period_type')):
        return False
    starts = [_day(r.get('period_start')) for r in (current, prior)]
    ends = [_day(r.get('period_end')) for r in (current, prior)]
    return bool(all(starts+ends) and ends[0].year == ends[1].year+1
                and abs((_year_before(starts[0])-starts[1]).days) <= 7
                and abs((_year_before(ends[0])-ends[1]).days) <= 7
                and abs((ends[0]-starts[0]).days-(ends[1]-starts[1]).days) <= 7)


def _compare(metric, label, current, prior, *, kind='yoy'):
    delta = current['value']-prior['value']
    pct = delta/prior['value']*100 if prior['value'] > 0 else None
    if not math.isfinite(delta) or pct is not None and not math.isfinite(pct):
        return None
    return dict(metric=metric, label=label, kind=kind, status='calculated',
                currency=current['currency'], unit='currency_units',
                current=current, prior=prior, inputs=dict(current=current['value'], prior=prior['value']),
                difference=delta, growth_pct=pct if kind == 'yoy' else None, change_pp=None,
                formula='本期金额 − 对比期金额；同比＝差额 ÷ 正的上年同期金额 × 100%',
                note='基期为零或负值，只列金额差异，不把扭亏或亏损变化写成增长率。' if prior['value'] <= 0
                     else '同口径上年同期比较。' if kind == 'yoy' else '同报告期与上次研究记录的差异，不是同比增速。')


def _source(obs):
    return {key: obs.get(key) for key in ('source', 'source_url', 'published_at', 'period_start', 'period_end')}


def _event_evidence(research, at):
    values = research.get('events') if isinstance(research, dict) else None
    evidence = []
    for event in values if isinstance(values, list) else []:
        if not isinstance(event, dict):
            continue
        published = _day(str(event.get('date') or event.get('published_at') or '')[:10])
        link = _url(event.get('url') or event.get('source_url'))
        if not published or published > at or not link or not _text(event.get('source')):
            continue
        if event.get('symbol') and research.get('symbol') and event['symbol'] != research['symbol']:
            continue
        event_id = event.get('id')
        event_id = str(event_id) if isinstance(event_id, (str, int)) else None
        evidence.append(dict(kind='event', id=event_id, title=_text(event.get('title')),
                             published_at=published.isoformat(), source=event['source'], source_url=link))
    return evidence


def _structured(research, rows, at, gaps):
    """Retain qualified structured records; never infer them from prose/news."""
    drivers = []
    financials = _financials(research)
    latest = rows[0] if rows else {}
    for key, label in (('segments', '经营分部'), ('guidance', '管理层指引'), ('consensus', '公布前一致预期')):
        values = research.get(key, financials.get(key))
        values = values if isinstance(values, list) else []
        accepted = []
        for record in values:
            if not isinstance(record, dict):
                continue
            published = _day(record.get('published_at'))
            start, end = _day(record.get('period_start')), _day(record.get('period_end'))
            metric = record.get('metric')
            amount = _number(record.get('value'))
            if not (published and published <= at and start and end and start <= end
                    and _kind(record.get('period_type'))
                    and isinstance(metric, str) and metric in dict(METRICS) and amount is not None
                    and record.get('unit') == 'currency_units'
                    and re.fullmatch(r'[A-Z]{3}', str(record.get('currency', '')))
                    and all(_known(record.get(k)) for k in ('source', 'scope', 'net_income_definition'))
                    and _url(record.get('source_url'))):
                continue
            if key == 'segments' and (not _text(record.get('segment')) or end > published):
                continue
            if key == 'consensus':
                release = _day(latest.get('published_at'))
                if not release or published >= release or any(record.get(k) != latest.get(k) for k in
                        ('period_start', 'period_end', 'currency', 'unit', 'scope', 'net_income_definition')):
                    continue
            clean = {k: record.get(k) for k in ('segment', 'metric', 'unit', 'currency',
                'period_type', 'period_start', 'period_end', 'published_at', 'source', 'source_url')}
            clean.update(value=amount, segment=_text(record.get('segment')))
            accepted.append(clean)
        if accepted:
            drivers.append(dict(kind=key, label=label, status='evidence_only', records=accepted,
                                note='仅列结构化原始证据，未由新闻推断驱动、指引或超预期结论。'))
        else:
            gaps.append(label+'的合格结构化证据尚未取得，未从标题、净利润变化或股价反应补造。')
    return drivers


def build(research, previous=None, thesis=None, as_of=None):
    """Return JSON-safe financial changes and human review cues, without mutation.

    ``previous`` is a raw research record or frozen analysis snapshot containing
    ``financials.reports``. Each comparison carries its own inputs and evidence.
    Missing publication dates remain null and cannot prove historical availability.
    """
    at = _at(as_of)
    research = research if isinstance(research, dict) else {}
    previous = previous if isinstance(previous, dict) else {}
    non_equity = bool(research.get('security_type') and research.get('security_type') != 'EQUITY')
    gaps, comparisons, sources, snapshot_changes = [], [], [], []
    if (research.get('symbol') and previous.get('symbol') and research['symbol'] != previous['symbol']):
        gaps.append('上次研究证券身份不同，未用于历史快照比较。')
        previous = {}
    rows, financials, conflict = _rows(research, at, gaps)
    oldrows, oldfinancials, oldconflict = _rows(previous, at, gaps)
    if non_equity:
        rows, oldrows = [], []
        gaps.append('此证券不是已识别的公司普通股票，未套用公司业绩比较模板。')
    company = research.get('company') if isinstance(research.get('company'), dict) else {}
    cash_status, cash_note = _cash_applicability(company, research.get('name'))
    if cash_status != 'applicable':
        gaps.append(cash_note)
    current_by_type = {}
    for row in rows:
        current_by_type.setdefault(PERIODS[row['period_type']], row)
    if not rows:
        gaps.append('尚无可核验的财务报告，未生成业绩增速或净利率变化。')
    elif (at-_day(rows[0]['period_end'])).days > 550:
        gaps.append('最近取得的报告期超过550天；以下仅为带日期的历史对照，不能当作最新经营状态。')
    for kind, current in current_by_type.items():
        prior = next((row for row in rows if _yoy_period(current, row)), None)
        if prior is None:
            gaps.append(current['period_end']+'缺少起止日可核验的同口径上年同期，未用相邻期或全年替代。')
            continue
        paired = {}
        for metric, label in METRICS:
            if metric == 'operating_cash_flow' and cash_status != 'applicable':
                continue
            a, error_a = _observation(current, metric, financials, at)
            b, error_b = _observation(prior, metric, financials, at)
            if not a or not b:
                gaps.extend(error for error in (error_a, error_b) if error)
                continue
            if not _same_basis(a, b, net_income=metric == 'net_income'):
                gaps.append(label+'的原币、金额单位、来源或会计口径不同，未拼接比较。')
                continue
            item = _compare(metric, label, a, b)
            if item:
                comparisons.append(item)
                paired[metric] = (a, b)
                sources.extend((_source(a), _source(b)))
                if not a['published_at'] or not b['published_at']:
                    gaps.append('部分输入缺少披露日期；当前金额比较不能证明历史时点已经可得。')
            else:
                gaps.append(label+'变化超出有限数值范围，暂停计算。')
        if 'revenue' in paired and 'net_income' in paired:
            ra, rb = paired['revenue']; na, nb = paired['net_income']
            if ra['value'] > 0 and rb['value'] > 0 and _same_basis(ra, na) and _same_basis(rb, nb):
                margin_a, margin_b = na['value']/ra['value']*100, nb['value']/rb['value']*100
                if all(math.isfinite(v) for v in (margin_a, margin_b, margin_a-margin_b)):
                    comparisons.append(dict(metric='net_margin', label='净利润率', kind='yoy', status='calculated',
                        currency=ra['currency'], unit='percentage_point', current=dict(_period(current), value=margin_a, unit='percent'),
                        prior=dict(_period(prior), value=margin_b, unit='percent'), difference=margin_a-margin_b,
                        change_pp=margin_a-margin_b, growth_pct=None,
                        inputs=dict(current=dict(revenue=ra, net_income=na), prior=dict(revenue=rb, net_income=nb)),
                        formula='本期净利润 ÷ 本期营业收入 × 100% − 上年同期净利润率',
                        note='差异单位为百分点，不是净利润率的增长百分比。'))
    # Snapshot deltas stay separate from year-over-year operating comparisons.
    if rows and oldrows:
        newest, oldnewest = rows[0], oldrows[0]
        if newest['period_end'] > oldnewest['period_end']:
            snapshot_changes.append(dict(kind='new_period', label='取得新一期财务资料',
                current=_period(newest), prior=_period(oldnewest), note='报告期更新，不据此直接计算相邻期业绩增速。'))
        for current in rows:
            old = next((r for r in oldrows if PERIODS[r['period_type']] == PERIODS[current['period_type']]
                        and r.get('period_start') == current.get('period_start') and r['period_end'] == current['period_end']), None)
            if not old:
                continue
            for metric, label in METRICS:
                if metric == 'operating_cash_flow' and cash_status != 'applicable':
                    continue
                a, _ = _observation(current, metric, financials, at)
                b, _ = _observation(old, metric, oldfinancials, at)
                if a and b and _same_basis(a, b, net_income=metric == 'net_income') and a['value'] != b['value']:
                    item = _compare(metric, label+'同报告期记录变化', a, b, kind='same_period_revision')
                    if item:
                        snapshot_changes.append(item)
                        sources.extend((_source(a), _source(b)))
    drivers = [] if non_equity else _structured(research, rows, at, gaps)
    events, oldevents = _event_evidence(research, at), _event_evidence(previous, at)
    oldkeys = {(e.get('id'), e['source_url'], e['published_at']) for e in oldevents}
    newevents = [e for e in events if (e.get('id'), e['source_url'], e['published_at']) not in oldkeys]
    reason = _text(thesis.get('text')) if isinstance(thesis, dict) else _text(thesis)
    review_date = _day(thesis.get('review_date')) if isinstance(thesis, dict) else None
    evidence = newevents + [dict(kind='financial_report', **_source(dict(row,
        source=_text(row.get('source') or financials.get('source')), source_url=row.get('source_url') or financials.get('source_url'))))
        for row in rows if _day(row.get('published_at')) and _text(row.get('source') or financials.get('source'))
        and _url(row.get('source_url') or financials.get('source_url'))]
    cues = []
    if snapshot_changes:
        cues.append('财务报告期或同报告期记录有变化，请核对原持有理由。')
    elif not previous and any(item['kind'] == 'financial_report' for item in evidence):
        cues.append('首次汇总带披露日期的财报证据，可与手动填写的理由逐项核对。')
    if newevents:
        cues.append('有新增带日期的相关资讯，请打开原文复核。')
    if review_date and review_date <= at:
        cues.append('已到手动设置的复核日期。')
    thesis_review = dict(reason=reason, review_date=review_date.isoformat() if review_date else None,
        status='missing_reason' if not reason else 'needs_review' if cues else 'unchanged',
        needs_review=bool(reason and cues), cues=cues, evidence=evidence,
        note='保留你填写的理由与带日期证据；未根据文本关键词推断支持、证伪或买卖结论。')
    for row in rows:
        source = _text(row.get('source') or financials.get('source'))
        link = _url(row.get('source_url') or financials.get('source_url'))
        if source and link:
            sources.append(dict(source=source, source_url=link, published_at=row.get('published_at'),
                                period_start=row.get('period_start'), period_end=row.get('period_end')))
    for driver in drivers:
        sources.extend(_source(record) for record in driver['records'])
    unique_sources = []
    for source in sources:
        if source not in unique_sources:
            unique_sources.append(source)
    status = 'not_applicable' if non_equity else 'partial' if comparisons and gaps else 'available' if comparisons else 'conflict' if conflict else 'insufficient'
    return dict(version=VERSION, status=status, as_of=at.isoformat(), comparisons=comparisons,
                current_period=_period(rows[0]) if rows else None,
                prior_period=_period(oldrows[0]) if oldrows else None,
                snapshot_changes=snapshot_changes, drivers=drivers, thesis_review=thesis_review,
                gaps=list(dict.fromkeys(gaps)), sources=unique_sources,
                applicability=cash_status)
