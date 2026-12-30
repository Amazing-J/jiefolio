"""Read-only, attributable research-price references, never inferred entry prices.

This module deliberately does not derive valuation from the historical dividend
score. It does not fetch sources, update a watch, or enable a price condition.
"""
from __future__ import annotations

from collections import defaultdict
import calendar
from datetime import date, datetime, timedelta, timezone
import json
import math
from pathlib import Path
import re
import statistics
from urllib.parse import urlsplit


REPORTS_PATH = None
VERSION = 'verified-research-reference-v1'
CURRENT_DAYS = 90
REVIEW_DAYS = 180
MAX_CONSENSUS_AGE = 30
MAX_ROLLING_DATE_SPREAD = 31
DISPERSION_NOTICE = .30  # Product review threshold, not a valuation standard.


def _day(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise ValueError('日期缺失或无效')
    try:
        return date.fromisoformat(value) if len(value)==10 else datetime.fromisoformat(value.replace('Z','+00:00')).date()
    except (ValueError, TypeError, OverflowError):
        raise ValueError('日期缺失或无效') from None


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) and number>0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _text(value):
    return value.strip() if isinstance(value, str) else ''


def _texts(value):
    return [_text(part) for part in value if _text(part)] if isinstance(value, list) else []


def _url(value):
    try:
        parsed = urlsplit(value)
        if (not isinstance(value, str) or len(value)>3000 or any(ord(char)<=32 for char in value)
                or parsed.scheme!='https' or not parsed.hostname or parsed.username or parsed.password):
            return None
        return value
    except (ValueError, TypeError, AttributeError):
        return None


def _security(symbol, currency):
    if not isinstance(symbol, str) or not isinstance(currency, str):
        return False
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9.\-]{0,24}',symbol):
        return False
    inferred = 'HKD' if symbol.endswith('.HK') else 'CNY' if symbol.endswith(('.SS','.SZ')) else 'USD'
    return currency==inferred and currency in ('CNY','HKD','USD')


def _horizon(value):
    if not isinstance(value, dict):
        return None
    kind = value.get('kind')
    if kind=='months' and type(value.get('months')) is int and 0<value['months']<=120:
        return dict(kind='months',months=value['months'])
    if kind in ('date','as_of'):
        try:
            return dict(kind=kind,date=_day(value.get('date')).isoformat())
        except ValueError:
            pass
    return None


def _months_after(day,months):
    value=day.year*12+day.month-1+months
    year,month=divmod(value,12)
    month+=1
    try:
        return day.replace(year=year,month=month,day=min(day.day,calendar.monthrange(year,month)[1]))
    except (ValueError,OverflowError):
        return None


def _source_records(records):
    if records is not None:
        if isinstance(records, dict):
            records = records.get('reports')
        return (records, None) if isinstance(records,list) else ([], '研究来源清单结构无效')
    if REPORTS_PATH is None:return [], '尚无人工核验的原始研报记录'
    try:
        if REPORTS_PATH.is_symlink() or REPORTS_PATH.stat().st_size>8_000_000:
            return [], '研究来源清单文件无效或超过读取上限'
        value = json.loads(REPORTS_PATH.read_text(encoding='utf-8'))
        return _source_records(value)
    except FileNotFoundError:
        return [], '尚无人工核验的原始研报记录'
    except (OSError,ValueError,UnicodeError):
        return [], '研究来源清单读取失败，未据此生成参考价'


def _normal_report(raw, symbol, currency, at):
    """Return a same-security record; identity-verified records supersede older ones."""
    if not isinstance(raw,dict) or raw.get('symbol')!=symbol:
        return None
    issues=[]
    if raw.get('currency')!=currency or not _security(symbol,currency):
        return None
    ident = _text(raw.get('id') or raw.get('report_id'))
    institution_id = _text(raw.get('institution_id')).casefold()
    institution = _text(raw.get('institution')) or institution_id
    source = _url(raw.get('source_url'))
    page = raw.get('page')
    digest = _text(raw.get('sha256')).lower()
    if not ident or not institution_id:
        issues.append('报告或机构标识缺失')
    if raw.get('primary_verified') is not True:
        issues.append('原始研报尚未核验')
    if source is None or type(page) is not int or page<1 or not re.fullmatch(r'[a-f0-9]{64}',digest):
        issues.append('原文链接、页码或原始文件hash未核验')
    try:
        published = _day(raw.get('report_date'))
        if published>at:
            issues.append('报告日期在未来')
    except ValueError:
        published=None
        issues.append('报告日期缺失或无效')
    try:
        verified = _day(raw.get('verified_at'))
        if verified>at or (published and verified<published):
            issues.append('核验日期在未来或早于报告日期')
    except ValueError:
        verified=None
        issues.append('原文核验日期缺失或无效')
    integrity_valid = not issues
    kind = raw.get('target_kind')
    point = _number(raw.get('target_value',raw.get('target_point')))
    low, high = _number(raw.get('target_low')), _number(raw.get('target_high'))
    shape = 'none'
    if kind=='none':
        if any(raw.get(key) is not None for key in ('target_value','target_point','target_low','target_high')):
            issues.append('未给目标价记录不得同时包含价格')
        point=low=high=None
    elif kind in ('target_price','fair_value'):
        if point is not None:
            if (low is not None and low!=point) or (high is not None and high!=point):
                issues.append('点目标与区间混合，需逐项核验')
            low=high=point
            shape='point'
        elif low is not None and high is not None and low<=high:
            shape='interval'
        else:
            issues.append('目标价格必须为有效正数点值或有序区间')
            point=low=high=None
    else:
        issues.append('目标类型未核验')
        point=low=high=None
    method = _text(raw.get('method'))
    if kind!='none' and not method:
        issues.append('估值方法未核验')
    age = (at-published).days if published else None
    age_status = 'current' if age is not None and 0<=age<=CURRENT_DAYS else 'review' if age is not None and CURRENT_DAYS<age<=REVIEW_DAYS else 'historical'
    status = 'invalid' if not integrity_valid else 'incomplete' if issues else 'no_target' if kind=='none' else age_status
    assumptions,risks = _texts(raw.get('assumptions')),_texts(raw.get('risks'))
    gaps=[]
    if kind!='none' and not assumptions:
        gaps.append('关键假设未完整记录')
    if kind!='none' and not risks:
        gaps.append('主要风险未完整记录')
    horizon = _horizon(raw.get('horizon'))
    # A future-price target cannot target a date already passed at review time.
    expires=(_day(horizon['date']) if horizon and horizon['kind']=='date' else
             _months_after(published,horizon['months']) if horizon and horizon['kind']=='months' and published else None)
    if expires is not None and expires<at and status=='current':
        status='review'
        gaps.append('原文明示的目标期限已届满，需重新复核')
    return dict(id=ident,report_id=ident,symbol=symbol,currency=currency,
                institution_id=institution_id,institution=institution,
                date=published.isoformat() if published else None,report_date=published.isoformat() if published else None,
                target_kind=kind,target_value=point,target_low=low,target_high=high,shape=shape,
                horizon=horizon,horizon_text=_text(raw.get('horizon_text')),basis_period=_text(raw.get('basis_period')) or None,
                method=method,assumptions=assumptions,risks=risks,source_url=source,page=page if type(page) is int and page>0 else None,
                sha256=digest if re.fullmatch(r'[a-f0-9]{64}',digest) else None,
                verified_at=(raw['verified_at'].isoformat() if isinstance(raw.get('verified_at'),(date,datetime)) else raw.get('verified_at')) if verified else None,
                status=status,age_days=age,age_status=age_status,can_copy=False,
                issues=issues,gaps=gaps,_integrity=integrity_valid,_published=published)


def _action_issues(item, actions, at):
    blocked=[]
    for action in actions if isinstance(actions,list) else []:
        if not isinstance(action,dict) or action.get('target_basis_verified') is True:
            continue
        if action.get('symbol') and action['symbol']!=item['symbol']:
            continue
        kind=str(action.get('kind') or action.get('type') or 'split').lower()
        if kind in ('dividend','cash_dividend','ordinary_dividend'):
            continue
        try:
            action_day=_day(action.get('date'))
        except ValueError:
            blocked.append('公司行动日期未核验，旧研报每股口径待复核')
            continue
        if item['_published']<action_day<=at:
            blocked.append(action_day.isoformat()+'发生拆股、送转或其他资本变动，目标价每股口径未复核')
    return list(dict.fromkeys(blocked))


def _summary(items):
    result=dict(status='unavailable',low=None,high=None,median=None,institutions=0,
                institution_ids=[],horizon=None,basis_period=None,target_kind=None,
                dispersion=None,report_ids=[],groups=[])
    groups=defaultdict(list)
    for item in items:
        if item['status']!='current' or item['shape']!='point' or not item['horizon'] or not item['basis_period']:
            continue
        key=(item['target_kind'],item['basis_period'].strip().upper(),json.dumps(item['horizon'],sort_keys=True))
        groups[key].append(item)
    comparable=[]
    for (kind,basis,horizon_key),rows in groups.items():
        if len({row['institution_id'] for row in rows})<2:
            continue
        horizon=json.loads(horizon_key)
        if horizon['kind']=='months' and (max(row['_published'] for row in rows)-min(row['_published'] for row in rows)).days>MAX_ROLLING_DATE_SPREAD:
            continue
        values=[row['target_value'] for row in rows]
        median=statistics.median(values)
        comparable.append(dict(status='available',low=min(values),high=max(values),median=median,
                               institutions=len(rows),institution_ids=sorted(row['institution_id'] for row in rows),
                               horizon=horizon,basis_period=basis,target_kind=kind,
                               dispersion=(max(values)-min(values))/median,report_ids=[row['id'] for row in rows]))
    result['groups']=comparable
    if comparable:
        largest=max(group['institutions'] for group in comparable)
        preferred=[group for group in comparable if group['institutions']==largest]
        if len(preferred)==1:
            result.update(preferred[0])
        else:
            result['status']='incomparable'
    return result


def _consensus(value,symbol,currency,at):
    result=dict(status='unavailable',label='富途近3个月聚合参考',low=None,average=None,high=None,
                analyst_count=None,update_date=None,source_url='https://openapi.futunn.com/futu-api-doc/quote/get-research-analyst-consensus.html',
                limitations=['人数是评级分析师人数，不是已核验独立机构目标价样本数；更新日是聚合更新时间，不是原始研报日期。',
                             '聚合参考不与逐篇已核验研报混合，不代表买入价；原始报告期限与估值方法未由该接口提供。'],issues=[])
    if not isinstance(value,dict) or not value:
        return result
    if value.get('symbol')!=symbol or value.get('currency')!=currency or value.get('market_binding_verified') is not True:
        result['issues'].append('聚合参考的证券及原币绑定未核验')
    low,average,high=(_number(value.get(name,value.get(alias))) for name,alias in [('lowest','low'),('average','mean'),('highest','high')])
    if low is None or average is None or high is None or not low<=average<=high:
        result['issues'].append('聚合目标价缺失、非正数或区间顺序无效')
    count=value.get('analyst_count',value.get('total'))
    count_number=_number(count) if type(count) in (int,float) else None
    valid_count=count_number is not None and count_number<=100000 and count_number.is_integer()
    if not valid_count:
        result['issues'].append('评级分析师人数未取得有效正整数')
    try:
        updated=_day(value.get('update_date',value.get('update_time_str')))
        if not 0<=(at-updated).days<=MAX_CONSENSUS_AGE:
            result['issues'].append('聚合更新时间在未来或超过30天')
    except ValueError:
        updated=None
        result['issues'].append('聚合更新时间未核验')
    if not result['issues']:
        result.update(status='available',low=low,average=average,high=high,analyst_count=int(count),update_date=updated.isoformat())
    return result


def build_reference(symbol,currency,records=None,consensus=None,history_splits=None,as_of=None):
    at=_day(as_of) if as_of is not None else datetime.now(timezone(timedelta(hours=8))).date()
    limitations=['机构估值目标与个人买入关注价含义不同；本模块不生成默认买入价，也不修改自选条件。',
                 '90／180天是产品资料复核窗口，不表示券商观点自动撤销；样本统计不是全市场一致预期。',
                 '估值基期与目标实现期限分别记录，未明示期限不按通常12个月推定。']
    raw,load_error=_source_records(records)
    if load_error:
        limitations.append(load_error)
    items=[]
    if _security(symbol,currency):
        for value in raw:
            item=_normal_report(value,symbol,currency,at)
            if item is not None:
                items.append(item)
    else:
        limitations.append('证券代码与币种不匹配，未生成专业参考')
    # Exact duplicate mirrors are one observation. Different originals from an
    # institution remain visible, but only its latest verified report can vote.
    unique={}
    for item in items:
        key=item['sha256'] or (item['institution_id'],item['id'])
        if key not in unique:
            unique[key]=item
        else:
            previous=unique[key]
            # One original PDF cannot become additional independent evidence
            # through a mirror, relabelled author, or changed publication date.
            signature=lambda row: (row['institution_id'],row['date'],row['target_kind'],row['target_value'],row['target_low'],row['target_high'])
            if signature(previous)!=signature(item):
                previous['_integrity']=False
                previous['status']='invalid'
                previous['issues'].append('同一原始PDF出现冲突机构、日期或目标值，须重新核验')
    items=list(unique.values())
    latest={}
    for item in items:
        if item['_integrity']:
            institution=item['institution_id']
            previous=latest.get(institution)
            if previous is None or (item['date'],item['id'])>(previous['date'],previous['id']):
                latest[institution]=item
    conflicts=set()
    for institution,newest in latest.items():
        same_day=[item for item in items if item['_integrity'] and item['institution_id']==institution and item['date']==newest['date']]
        signatures={(item['target_kind'],item['target_value'],item['target_low'],item['target_high']) for item in same_day}
        if len(signatures)>1:
            conflicts.add(institution)
    for item in items:
        if item['_integrity'] and item['institution_id'] in conflicts and item['date']==latest[item['institution_id']]['date']:
            item['status']='conflicting'
            item['issues'].append('同机构同日有冲突目标，无法仅按报告ID确定更新顺序')
        elif item['_integrity'] and latest.get(item['institution_id']) is not item:
            item['status']='superseded'
            item['gaps'].append('该机构已有更新的已核验报告；旧目标仅供历史核对')
        elif item['_integrity'] and item['target_kind']!='none':
            actions=_action_issues(item,history_splits,at)
            if actions:
                item['status']='blocked'
                item['issues'].extend(actions)
        item['can_copy']=item['status']=='current' and item['shape']=='point'
    summary=_summary(items)
    if any(item['status']=='current' and not item['horizon'] for item in items):
        limitations.append('部分原报告未明示目标价期限，仅逐条展示，不合成为同期限目标中位。')
    if summary['dispersion'] is not None and summary['dispersion']>DISPERSION_NOTICE:
        limitations.append('样本目标价分歧超过30%产品观察线，应先核对假设差异，不把中位当成确定价值。')
    if summary['status']=='incomparable':
        limitations.append('存在同样本数的不同估值基期／期限组，未任选一组给出唯一中位。')
    current=any(item['status']=='current' for item in items)
    status='available' if current else 'review' if any(item['status']=='review' for item in items) else 'blocked' if any(item['status'] in ('blocked','conflicting') for item in items) else 'historical' if any(item['status']=='historical' for item in items) else 'unavailable'
    verified_dates=[_day(item['verified_at']) for item in items if item['_integrity'] and item.get('verified_at')]
    items.sort(key=lambda item: (item['date'] or '',item['institution_id']),reverse=True)
    for item in items:
        item.pop('_integrity');item.pop('_published')
    return dict(version=VERSION,symbol=symbol,currency=currency,status=status,label='已核验机构估值参考',items=items,
                summary=summary,consensus=_consensus(consensus,symbol,currency,at) if _security(symbol,currency) else _consensus(None,symbol,currency,at),
                limitations=limitations,updated_at=max(verified_dates).isoformat() if verified_dates else None)
