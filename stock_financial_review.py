"""Read-only, reproducible checks on a single dated annual financial record.

No price targets, forecasts, dividend coverage, or valuation proxies are created.
Missing units, period scope, cash-flow signs and conflicts cause abstention.
"""
from datetime import date, datetime
import math
import re
from urllib.parse import urlsplit

VERSION = 'financial-evidence-v1'
FIELDS = ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure')
CHECKS = (
    ('net_margin', '报表净利润率', 'percent', '净利润 ÷ 营业收入'),
    ('cash_conversion', '经营现金流／净利润', 'multiple', '经营活动现金流 ÷ 正净利润'),
    ('cash_after_capex', '经营现金流扣资本支出', 'amount', '经营活动现金流 − 已核符号的资本支出'),
)
NONFINANCIAL_SECTORS = {
    'basic materials', 'communication services', 'consumer cyclical', 'consumer defensive',
    'energy', 'healthcare', 'industrials', 'real estate', 'technology', 'utilities',
    '原材料', '基础材料', '通信服务', '电信服务', '可选消费', '必需消费', '必需消费品',
    '非必需消费品', '能源', '医疗保健', '工业', '制造业', '房地产', '信息技术', '公用事业',
}
NONFINANCIAL_INDUSTRIES = (
    'manufactur', 'industrial machinery', 'software', 'hardware', 'semiconductor',
    'pharmaceutical', 'biotechnology', 'medical', 'healthcare', 'utilities',
    'electric', 'oil', 'gas', 'mining', 'metals', 'telecom', 'retail', 'restaurant',
    'food', 'beverage', 'automobile', 'auto parts', 'airlines', 'aerospace',
    'hotel', 'entertainment', 'real estate development', 'real estate services',
    '煤炭', '石油', '电力', '水务', '家电', '机械', '制造', '医药', '医疗', '软件',
    '半导体', '电信', '互联网', '通信', '钢铁', '有色', '化工', '食品', '饮料', '零售',
    '汽车', '运输', '物流', '房地产开发', '房地产服务',
)


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        value = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return value if math.isfinite(value) else None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _url(value):
    try:
        p = urlsplit(value)
        return value if isinstance(value, str) and p.scheme == 'https' and p.hostname and not p.username and not p.password and not any(c.isspace() for c in value) else None
    except (ValueError, TypeError, AttributeError):
        return None


def _cash_applicability(company, name):
    placeholders = {'unknown', 'unclassified', 'n/a', 'na', 'none', 'null', '-', '—', '未知', '待核实', '待核验', '未分类'}
    text = ' '.join(company[k].strip() for k in ('sector', 'industry')
                    if isinstance(company.get(k), str) and company[k].strip().casefold() not in placeholders)
    identity = (text+' '+str(name or '')+' '+str(company.get('name') or '')).casefold()
    if company.get('is_reit') is True or any(term in identity for term in (
            'financial', 'finance', 'bank', 'insurance', 'reit', 'credit services',
            'capital markets', 'asset management', 'securities', '银行', '保险', '证券', '金融', '信托')):
        return 'not_applicable', '银行、保险、证券及REIT等不用通用经营现金流模板判断现金回款或派息能力。'
    sector = company.get('sector')
    industry = company.get('industry')
    known_sector = isinstance(sector, str) and sector.strip().casefold() in NONFINANCIAL_SECTORS
    known_industry = isinstance(industry, str) and any(term in industry.casefold() for term in NONFINANCIAL_INDUSTRIES)
    if not known_sector and not known_industry:
        return 'unverified', '尚未识别为适用的非金融行业，现金流模板的适用性待核实。'
    return 'applicable', '按非金融企业作报表核对，结果仍需结合业务和营运资金变化。'


def build(financials, company=None, *, name='', security_type=None, as_of=None):
    """Use one annual row only. Never combine reports across currencies/periods."""
    at = as_of.date() if isinstance(as_of, datetime) else as_of if isinstance(as_of, date) else _day(as_of) if as_of else date.today()
    if at is None:
        raise ValueError('财务复核日期无效')
    financials = financials if isinstance(financials, dict) else {}
    company = company if isinstance(company, dict) else {}
    applicability, applicability_note = _cash_applicability(company, name)
    checks = [dict(key=key, label=label, unit=unit, formula=formula, value=None,
                   status='missing', reason='尚无可核验的年度报表。', inputs={}, evidence={})
              for key, label, unit, formula in CHECKS]
    result = dict(version=VERSION, status='missing', period_end=None, period_type='annual', currency=None,
                  unit=None, source=None, source_url=None, period_start=None, published_at=None,
                  applicability=applicability, applicability_note=applicability_note, checks=checks,
                  notes=['只核对已取得的报表金额，不据此给买卖评分、目标价或股息安全结论。',
                         '经营现金流扣资本支出不是完整FCFF，也不等于可分红金额。',
                         '会计范围与净利润具体定义以来源为准，尚未独立核对公司原始披露。'])

    def stop(status, reason):
        result['status'] = status
        for check in checks:
            check.update(status=status, reason=reason)
        return result

    if security_type and security_type != 'EQUITY':
        return stop('not_applicable', '此证券不是已识别的公司普通股票，暂停公司财报模板。')
    reports = financials.get('reports')
    rows = [r for r in reports if isinstance(r, dict)
            and r.get('period_type') == 'annual' and _day(r.get('period_end'))
            and _day(r['period_end']) <= at] if isinstance(reports, (list, tuple)) else []
    if not rows:
        return stop('missing', '尚无标明有效报告期的年度金额；不使用季度金额代替全年。')
    end = max(r['period_end'] for r in rows)
    rows = [r for r in rows if r['period_end'] == end]
    result['period_end'] = end
    currencies = [r.get('currency') for r in rows]
    if not all(isinstance(c, str) and re.fullmatch(r'[A-Z]{3}', c) for c in currencies) or len(set(currencies)) != 1:
        return stop('conflict', '最新同报告期币种缺失或存在多个币种，不拼接计算。')
    result['currency'] = rows[0]['currency']
    for field in (*FIELDS, 'unit', 'capital_expenditure_convention', 'period_start', 'published_at', 'scope', 'net_income_definition'):
        observed = [r[field] for r in rows if r.get(field) is not None]
        if field in FIELDS:
            values = {_number(v) for v in observed}
            if None in values:
                return stop('conflict', '同报告期含无效或非有限报表金额，暂停计算。')
        else:
            values = {str(v) for v in observed}
        if len(values) > 1:
            return stop('conflict', '同报告期报表金额或口径冲突，需先核对来源。')
    # Select one original record; missing fields are never assembled from others.
    report = max(rows, key=lambda r: sum(_number(r.get(k)) is not None for k in FIELDS))
    source = report.get('source') or financials.get('source')
    result.update(source=source.strip() if isinstance(source, str) else None,
                  source_url=_url(report.get('source_url') or financials.get('source_url')),
                  unit=report.get('unit') if isinstance(report.get('unit'), str) else None,
                  period_start=report.get('period_start') if isinstance(report.get('period_start'), str) else None,
                  published_at=report.get('published_at') if isinstance(report.get('published_at'), str) else None)
    if not result['source'] or not result['source_url']:
        return stop('missing', '报表来源或原文链接缺失，暂停计算。')
    if (at-_day(end)).days > 550:
        return stop('stale', '最近取得的年度报告期超过550天，保留原报表，暂停当前复核。')
    if result['unit'] != 'currency_units':
        return stop('missing', '金额单位尚未明确，不能默认原值为元、万元或亿元。')
    start = _day(result['period_start'])
    if report.get('period_start') is not None and (not start or not 360 <= (_day(end)-start).days <= 371):
        return stop('conflict', '年度起止日异常或并非完整年度，暂停通用年度复核。')
    if not start:
        result['notes'].append('来源标记为年度；完整起止日尚未取得，不作年度间增速比较。')
    published = _day(result['published_at'])
    if report.get('published_at') is not None and (not published or published > at or published < _day(end)):
        return stop('conflict', '财报披露日期无效，暂停计算。')
    if not published:
        result['notes'].append('披露日期未取得，不能将报告期末当作当时已知日期用于历史回测。')
    field_evidence = report.get('field_evidence')
    if field_evidence is not None and not isinstance(field_evidence, dict):
        return stop('conflict', '指标原始证据结构无效，暂停计算。')

    def original_evidence(field, value):
        # An explicit map is authoritative: never give an older field the
        # newest report's source, unit or cash-flow sign by filling a gap here.
        observation = field_evidence.get(field) if field_evidence is not None else {
            'value': value, 'currency': result['currency'], 'unit': result['unit'],
            'period_type': 'annual', 'period_end': end, 'source': result['source'],
            'source_url': result['source_url'], 'period_start': result['period_start'],
            'published_at': result['published_at'],
            'capital_expenditure_convention': report.get('capital_expenditure_convention'),
        }
        if not isinstance(observation, dict):
            return None, 'missing', '所需指标缺少原始证据，不能使用其他字段的较新来源补齐。'
        if (_number(observation.get('value')) != value
                or observation.get('currency') != result['currency']
                or observation.get('unit') != result['unit']
                or observation.get('period_type') != 'annual'
                or _day(observation.get('period_end')) != _day(end)):
            return None, 'conflict', '原始指标的金额、币种、单位或报告期与报表不一致，暂停该项计算。'
        owner = observation.get('source')
        reference = _url(observation.get('source_url'))
        if not isinstance(owner, str) or not owner.strip() or not reference:
            return None, 'missing', '所需指标的原始来源或链接缺失，不能继承其他字段的来源。'
        clean = dict(value=value, currency=result['currency'], unit=result['unit'],
                     period_type='annual', period_end=end, source=owner.strip(), source_url=reference)
        for key in ('period_start', 'published_at'):
            if observation.get(key) is not None:
                day = _day(observation[key])
                invalid = (not day or (key == 'published_at' and (day < _day(end) or day > at))
                           or (key == 'period_start' and not 360 <= (_day(end)-day).days <= 371)
                           or (key == 'period_start' and result[key] is not None and observation[key] != result[key]))
                if invalid:
                    return None, 'conflict', '原始指标的年度范围或披露日期冲突，暂停该项计算。'
                clean[key] = observation[key]
        for key in ('scope', 'net_income_definition'):
            declared = report.get(key)
            original = observation.get(key)
            if declared is not None and original is not None and declared != original:
                return None, 'conflict', '原始指标的会计范围或利润定义冲突，暂停该项计算。'
            if isinstance(original, str):
                clean[key] = original
        if 'published_at' not in clean and result['published_at'] is not None:
            warning = '部分输入缺少各自的披露日期，不能用于证明历史时点已知。'
            if warning not in result['notes']:
                result['notes'].append(warning)
        if field == 'capital_expenditure':
            convention = observation.get('capital_expenditure_convention')
            declared = report.get('capital_expenditure_convention')
            if convention is not None and declared is not None and convention != declared:
                return None, 'conflict', '资本支出原始证据与报表符号约定不一致，暂停该项计算。'
            if isinstance(convention, str):
                clean['capital_expenditure_convention'] = convention
        return clean, None, None

    def calculate(index, fields, fn, reason):
        check = checks[index]
        raw = {key: _number(report.get(key)) for key in fields}
        check['inputs'] = raw
        if any(value is None for value in raw.values()):
            check['reason'] = '同一报表中缺少所需金额，不跨期、跨币种或用收入估算补齐。'
            return
        for field, raw_value in raw.items():
            evidence, status, failure = original_evidence(field, raw_value)
            if evidence is None:
                check.update(status=status, reason=failure)
                return
            check['evidence'][field] = evidence
        scopes = {item['scope'] for item in check['evidence'].values() if item.get('scope')}
        if len(scopes) > 1:
            check.update(status='conflict', reason='所需指标的会计范围不同，暂停该项计算。')
            return
        starts = {item['period_start'] for item in check['evidence'].values() if item.get('period_start')}
        if len(starts) > 1:
            check.update(status='conflict', reason='所需指标的年度起始日不同，暂停跨期计算。')
            return
        try:
            value, failure = fn(raw)
        except (ArithmeticError, OverflowError, ValueError):
            value, failure = float('nan'), ''
        if value is not None and _number(value) is None:
            check.update(value=None, status='conflict', reason='计算结果超出有限数值范围，暂停展示该指标。')
            return
        check.update(value=value, status='calculated' if value is not None else 'not_applicable',
                     reason=reason if value is not None else failure)

    calculate(0, ('net_income', 'revenue'),
              lambda x: (x['net_income']/x['revenue'], '') if x['revenue'] > 0 else (None, '营业收入不为正，净利润率分母不适用。'),
              '同报告期报表金额的算术比值，不等于扣非净利率或盈利持续性结论。')
    if applicability != 'applicable':
        for check in checks[1:]:
            check.update(status='not_applicable' if applicability == 'not_applicable' else 'missing', reason=applicability_note)
    else:
        calculate(1, ('operating_cash_flow', 'net_income'),
                  lambda x: (x['operating_cash_flow']/x['net_income'], '') if x['net_income'] > 0 else (None, '净利润为零或亏损，不使用此现金回款比值。'),
                  '与1倍的差异需结合业务和营运资金变化核对，不据阈值判定公司优劣。')

        def after_capex(raw):
            capex = raw['capital_expenditure']
            convention = checks[2]['evidence']['capital_expenditure'].get('capital_expenditure_convention')
            if convention == 'cash_flow_signed' and capex <= 0:
                return raw['operating_cash_flow']+capex, ''
            if convention == 'outflow_positive' and capex >= 0:
                return raw['operating_cash_flow']-capex, ''
            return None, '资本支出符号约定缺失或与原值冲突，暂不猜测支出方向。'

        calculate(2, ('operating_cash_flow', 'capital_expenditure'), after_capex,
                  '仅为经营现金流扣资本支出的历史参考；未完整扣除并购、租赁等项目，不能当作可分红金额。')
    calculated = sum(c['status'] == 'calculated' for c in checks)
    result['status'] = 'calculated' if calculated == len(checks) else 'partial' if calculated else 'conflict' if any(c['status'] == 'conflict' for c in checks) else 'missing'
    return result
