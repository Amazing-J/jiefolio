#!/usr/bin/env python3
"""Offline method audit of a published top-20 observation set.

This tool never imports a ledger or modifies production caches. The optional
--fetch-missing flag reads only the adapter's named public Eastmoney documents.
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import statistics
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bond_fund_data
import bond_fund_scoring

CATEGORIES = {'short_bond': '短债／中短债', 'intermediate_bond': '中长期纯债', 'fixed_plus': '固收＋'}
ALIASES = {'short_bond': 'short_bond', '中短债': 'short_bond', '短债': 'short_bond',
           'long_bond': 'intermediate_bond', 'intermediate_bond': 'intermediate_bond',
           '长债': 'intermediate_bond', '中长期纯债': 'intermediate_bond',
           'fixed_plus': 'fixed_plus', '固收+': 'fixed_plus', '固收＋': 'fixed_plus'}
LIMITATIONS = [
    '观察集仅为原平台已发布的各池前20名，不能复刻未公开的完整筛选池及评分分母，不能称全市场复刻。',
    '本地调用当前自有评分模块独立重算，不使用原平台评分、经理或费率字段作为本地评分输入。两套分值的绝对高低不能直接比较。',
    '本地名次是该观察集中通过核验者的位次；有缺失时与原始位次的差值受覆盖影响。Spearman另在共同有效样本中带并列名次重新排名。',
    '当前抓取的公开档案未必是数据基准日当时可得版本；同一截止日不等于完整point-in-time复现。原平台历史起点、复权和舍入仍需逐项核对。',
    '数据一致性及因子解释性可以审计；哪套方法未来更合理，须使用独立、point-in-time样本外检验，不能从本次榜单差异推断。',
]


def number(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (ValueError, TypeError):
        return None
    return result if math.isfinite(result) else None


def average_ranks(values):
    """Ascending average ranks: ties occupy their mean 1-based position."""
    ordered = sorted(range(len(values)), key=values.__getitem__)
    ranks = [None]*len(values)
    index = 0
    while index < len(ordered):
        end = index+1
        while end < len(ordered) and values[ordered[end]] == values[ordered[index]]:
            end += 1
        rank = (index+1+end)/2
        for offset in range(index, end):
            ranks[ordered[offset]] = rank
        index = end
    return ranks


def spearman(x, y):
    if len(x) != len(y) or len(x) < 2:
        return None
    rx, ry = average_ranks(x), average_ranks(y)
    mx, my = statistics.mean(rx), statistics.mean(ry)
    numerator = sum((a-mx)*(b-my) for a, b in zip(rx, ry))
    denominator = math.sqrt(sum((a-mx)**2 for a in rx)*sum((b-my)**2 for b in ry))
    return numerator/denominator if denominator else None


def audit_replay_reported_growth(script, as_of, years=5):
    """Diagnostically reproduce published equityReturn arithmetic, not truth.

    The first selected observation is the cumulative-growth denominator, so
    its own daily growth cancels. Production cash-distribution inputs are never
    changed by this reconstruction.
    """
    result = dict(available=False, source_formula_ann=None, window_start=None, window_end=None,
                  sample_count=None, calendar_days=None, neutralized_anomaly_count=None,
                  source_rule='date > maxdate-years；累乘(1+equityReturn/100)，末值/首值按365/实际天数年化；日绝对增长>20%按原规则中和为0',
                  note='仅复现原算法以解释数值差异，不把中和异常或低精度增长率当作生产真值。现金分红法仍须逐笔公告核对。')
    try:
        if isinstance(years, bool) or not isinstance(years, int) or years < 1:
            raise ValueError('重放年限无效')
        cutoff = date.fromisoformat(str(as_of))
        raw = bond_fund_data._assignment(script, 'Data_netWorthTrend')
        if not isinstance(raw, list) or not raw:
            raise ValueError('没有可识别的原始增长序列')
        points = {}
        for row in raw:
            if not isinstance(row, dict):
                raise ValueError('原始增长记录格式无效')
            stamp = number(row.get('x'))
            if stamp is None:
                raise ValueError('原始增长日期无效')
            day = datetime.fromtimestamp(stamp/1000, bond_fund_data.TZ).date()
            if day > cutoff:
                continue
            if day in points and row.get('equityReturn') != points[day]:
                raise ValueError('同一日期的原始增长率存在冲突')
            points[day] = row.get('equityReturn')
        if not points:
            raise ValueError('截止日之前没有原始增长记录')
        end = max(points)
        try:
            start_limit = end.replace(year=end.year-years)
        except ValueError:
            start_limit = end.replace(year=end.year-years, day=28)
        selected = sorted((day, value) for day, value in points.items() if day > start_limit)
        if len(selected) < 2 or (selected[-1][0]-selected[0][0]).days <= 0:
            raise ValueError('原规则窗口不足两个日期')
        growths, anomalies = [], 0
        for day, value in selected:
            rate = number(value)
            if rate is None:
                raise ValueError(day.isoformat()+' 原增长率缺失或非有限，未补0')
            if abs(rate/100) > .20:
                rate = 0
                anomalies += 1
            growths.append(1+rate/100)
        # Equivalent to last cumulative growth / first cumulative growth.
        ratio = math.prod(growths[1:])
        days = (selected[-1][0]-selected[0][0]).days
        annualized = ratio**(365/days)-1
        if not math.isfinite(annualized):
            raise ValueError('重放年化数值无效')
        result.update(available=True, source_formula_ann=annualized,
                      window_start=selected[0][0].isoformat(), window_end=selected[-1][0].isoformat(),
                      sample_count=len(selected), calendar_days=days, neutralized_anomaly_count=anomalies,
                      error='')
    except (ValueError, TypeError, KeyError, OSError, OverflowError, ZeroDivisionError) as exc:
        result['error'] = str(exc)
    return result


def observation_set(baseline):
    selected, issues, families = [], [], set()
    rows = baseline.get('funds') or []
    for row in sorted((r for r in rows if isinstance(r, dict)),
                      key=lambda r: (str(r.get('category', '')), number(r.get('rank')) or math.inf, str(r.get('code', '')))):
        category = ALIASES.get(row.get('category'))
        if not category or row.get('is_index'):
            continue
        rank, code = number(row.get('rank')), str(row.get('code', ''))
        if rank is None or rank < 1 or rank > 20 or not re.fullmatch(r'\d{6}', code):
            issues.append(dict(code=code, reason='原记录缺少有效六位代码或前20名次，未纳入观察集'))
            continue
        family = str(row.get('base') or re.sub(r'(?:A/B|[ABCDEIRY](?:类)?)$', '', str(row.get('name') or code))).replace(' ', '')
        key = (category, family)
        if key in families:
            issues.append(dict(code=code, reason='同池母基金重复份额，保留较高原始名次代表'))
            continue
        families.add(key)
        selected.append(dict(code=code, name=row.get('name') or code, category=category,
                             external_category=row.get('category'), external_rank=rank,
                             external_score=number(row.get('score')), family=family, baseline=row))
    return selected, issues


class RawCache:
    def __init__(self, directory, output_directory, fetch_missing=False, fetcher=None):
        self.directory = Path(directory)
        self.output_directory = Path(output_directory)
        self.fetch_missing = fetch_missing
        self.fetcher = fetcher or bond_fund_data.fetch_text
        self.events = []

    def __call__(self, url):
        if not re.fullmatch(r'https://(?:fund\.eastmoney\.com/pingzhongdata/\d{6}\.js|fundf10\.eastmoney\.com/(?:jbgk|fhsp)_\d{6}\.html)', url):
            raise ValueError('审计只允许指定基金的三类原始公开文档')
        name = hashlib.sha256(url.encode()).hexdigest()[:18]+'.txt'
        for path in (self.directory/name, self.output_directory/name):
            if path.is_file():
                raw = path.read_bytes()
                if len(raw) > 8_000_000:
                    raise ValueError('原始缓存超过8MB')
                self.events.append(dict(url=url, path=str(path), status='cached', sha256=hashlib.sha256(raw).hexdigest()))
                return raw.decode('utf-8-sig')
        if not self.fetch_missing:
            self.events.append(dict(url=url, status='missing'))
            raise ValueError('原始缓存缺失（未启用--fetch-missing）：'+url)
        try:
            text = self.fetcher(url)
            if not isinstance(text, str) or len(text.encode()) > 8_000_000:
                raise ValueError('原始响应类型或大小无效')
            self.output_directory.mkdir(parents=True, exist_ok=True)
            path = self.output_directory/name
            path.write_text(text, encoding='utf-8')
            self.events.append(dict(url=url, path=str(path), status='fetched', sha256=hashlib.sha256(text.encode()).hexdigest()))
            return text
        except Exception as exc:
            self.events.append(dict(url=url, status='failed', error=str(exc)[:250]))
            raise


def _path_value(obj, path):
    value = obj
    for key in path.split('.'):
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def factor_explanation(local, baseline):
    metrics = local.get('metrics') or {}
    factors = [part for part in local.get('score_breakdown') or [] if isinstance(part, dict)]
    valid = [part for part in factors if number(part.get('percentile')) is not None]
    best = max(valid, key=lambda p: p['percentile']) if valid else None
    weakest = min(valid, key=lambda p: p['percentile']) if valid else None
    audits = []
    for source_path, local_key, label in [('stages.5y', 'window_return', '五年阶段累计回报'),
            ('metrics.ret_5y', 'window_annualized_return', '原ret_5y字段与本地年化（原口径仍须核对）'),
            ('metrics.mdd_5y', 'window_max_drawdown', '五年最大回撤'), ('metrics.vol_5y', 'window_volatility', '五年年化波动')]:
        external, own = number(_path_value(baseline, source_path)), number(metrics.get(local_key))
        audits.append(dict(label=label, external_field=source_path, external_value=external,
                           local_field=local_key, local_value=own,
                           local_minus_external=own-external if own is not None and external is not None else None,
                           note='同阶段标签数值审计；实际起点、原平台公式及复权舍入需进一步核对'))
    external_context = {key: baseline[key] for key in ('metrics', 'fund_info', 'manager', 'screening', 'score_detail', 'sub_scores')
                        if isinstance(baseline.get(key), dict)}
    notes = []
    for label, part in [('本地较强因子', best), ('本地较弱因子', weakest)]:
        if part:
            notes.append(f"{label}：{part.get('label', part.get('key', '未命名'))}，分位{part['percentile']:.2f}/100，贡献{part.get('points', '未核验')}分")
    for key, label in [('window_return', '累计回报'), ('window_max_drawdown', '最大回撤'), ('window_volatility', '年化波动')]:
        value = number(metrics.get(key))
        if value is not None:
            notes.append(f'本地所选窗口{label}{value*100:.4f}%')
    if not external_context:
        notes.append('原平台指标及经理／费率上下文未核验')
    else:
        notes.append('原平台已公开字段单独保留，未用于补齐本地输入；经理任期、费率有效日及原评分分母仍需独立核验')
    return dict(strongest_factor=best, weakest_factor=weakest, numeric_metric_audit=audits,
                explanation=notes, external_context=external_context,
                note='这些数字解释模型内的排序贡献，并非对名次差异的已识别因果分解。')


def compare_rows(observations, ranked, load_errors=None, source_replays=None):
    by_code = {row['code']: row for row in ranked}
    errors = load_errors or {}
    rows = []
    for observed in observations:
        local = by_code.get(observed['code'], {})
        local_rank = number(local.get('rank'))
        issues = list(local.get('rank_issues') or [])
        if observed['code'] in errors:
            issues.insert(0, errors[observed['code']])
        if local_rank is None and not issues:
            issues.append('未取得可比较的本地五年评分结果')
        row = dict(code=observed['code'], name=observed['name'], category=observed['category'],
            family=observed['family'], external_rank=observed['external_rank'], external_score=observed['external_score'],
            local_rank=local_rank, local_score=number(local.get('score')),
            delta=observed['external_rank']-local_rank if local_rank is not None else None,
            comparable=local_rank is not None, noncomparable_reasons=issues,
            local_model_version=local.get('model_version'), local_metrics=local.get('metrics', {}),
            local_factor_breakdown=local.get('score_breakdown', []), local_factor_basis=local.get('factor_basis'),
            local_screening_metadata=local.get('screening_metadata'),
            attribution=factor_explanation(local, observed['baseline']))
        replay = (source_replays or {}).get(observed['code'])
        if replay is not None:
            source_ann = number(replay.get('source_formula_ann'))
            published = number(_path_value(observed['baseline'], 'metrics.ret_5y'))
            own = number((local.get('metrics') or {}).get('window_annualized_return'))
            row['attribution']['source_reconstruction'] = dict(replay, published_ann=published, own_cash_ann=own,
                own_cash_window_start=(local.get('metrics') or {}).get('window_start'),
                own_cash_window_end=(local.get('metrics') or {}).get('window_end') or (local.get('metrics') or {}).get('as_of'),
                source_minus_published_bps=(source_ann-published)*10000 if source_ann is not None and published is not None else None,
                own_cash_minus_published_bps=(own-published)*10000 if own is not None and published is not None else None,
                own_cash_minus_source_bps=(own-source_ann)*10000 if own is not None and source_ann is not None else None)
        rows.append(row)
    return rows


def pool_statistics(rows):
    valid = [row for row in rows if row['comparable']]
    external = [row['external_rank'] for row in valid]
    local = [row['local_rank'] for row in valid]
    ex_shared, own_shared = average_ranks(external), average_ranks(local)
    for row, ex_rank, own_rank in zip(valid, ex_shared, own_shared):
        row['common_subset_comparison'] = dict(external_rank=ex_rank, local_rank=own_rank, delta=ex_rank-own_rank)
    external5 = {row['code'] for row in rows if row['external_rank'] <= 5}
    local5 = {row['code'] for row in valid if row['local_rank'] <= 5}
    overlap = external5 & local5
    denominator = min(len(external5), len(local5))
    differences = [abs(row['delta']) for row in valid]
    return dict(observation_count=len(rows), local_ranked_count=len(valid), common_valid_count=len(valid),
        coverage=len(valid)/len(rows) if rows else None, spearman_common=spearman(external, local),
        mean_abs_rank_difference=statistics.mean(differences) if differences else None,
        max_abs_rank_difference=max(differences) if differences else None,
        mean_abs_common_subset_difference=statistics.mean(abs(a-b) for a, b in zip(ex_shared, own_shared)) if valid else None,
        top5=dict(external_codes=sorted(external5), local_codes=sorted(local5), overlap_codes=sorted(overlap),
                  overlap_count=len(overlap), external_count=len(external5), local_count=len(local5),
                  overlap_fraction=len(overlap)/denominator if denominator else None,
                  note='按名次≤5取集合，并列可超过5只；覆盖不足会影响重合度，不能单独解释为方法优劣。'),
        denominator_note='相关性只在共同有效观察集中重新取平均并列名次；原平台完整评分分母未公开。')


def _md(value):
    return str(value).replace('|', '\\|').replace('\n', ' ')


def write_reports(report, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    (directory/'comparison.json').write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    all_rows = [row for pool in report['pools'].values() for row in pool['rows']]
    with (directory/'comparison.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        fields = ['category', 'code', 'name', 'external_rank', 'external_score', 'local_rank', 'local_score', 'delta', 'comparable', 'noncomparable_reasons']
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for row in all_rows:
            writer.writerow({key: '；'.join(row[key]) if key=='noncomparable_reasons' else row.get(key) for key in fields})
    lines = ['# 同观察集基金排名方法审计', '', f"数据基准：{report['as_of']}；外部模型：{report['external_model_version']}；本地模型：{report['local_method'].get('version', '未知')}。", '',
             '本报告使用离线基线作评估，不是生产榜单数据。', '', *['- '+text for text in LIMITATIONS], '']
    lines += ['## 复权口径实测', '',
        '诊断重放原公开增长率算法：先截到数据基准日，再选 date > 末日−5年，累乘(1+equityReturn/100)；以末日累计值÷首个窗口日累计值，按365÷实际天数年化。首个窗口日的增长率在分子分母中抵消。原规则把日绝对增长超过20%的记录中和为0，此处只复现并记录次数，不用于生产评分。缺失或非有限增长率拒绝重放，不补零。', '',
        '|代码|原已发布年化（小数）|原规则重放年化|独立现金法年化|重放−原发布（bp）|现金法−重放（bp）|中和数|',
        '|---|---:|---:|---:|---:|---:|---:|']
    window_notes = []
    for code in ('002438', '012229', '013814', '007415', '110017'):
        row = next((row for row in all_rows if row['code']==code), None)
        if row is None:
            continue
        replay = row['attribution'].get('source_reconstruction') or {}
        def display(key, digits=10):
            value = number(replay.get(key))
            return f'{value:.{digits}f}' if value is not None else '—'
        lines.append('|'+ '|'.join([code, display('published_ann'), display('source_formula_ann'), display('own_cash_ann'),
            display('source_minus_published_bps', 6), display('own_cash_minus_source_bps', 6), display('neutralized_anomaly_count', 0)])+'|')
        window_notes.append(f"- {code}：原规则窗口{replay.get('window_start') or '未核验'}至{replay.get('window_end') or '未核验'}；独立现金法窗口{replay.get('own_cash_window_start') or '未核验'}至{replay.get('own_cash_window_end') or '未核验'}。")
    lines += ['', *window_notes, '', '接近原发布值说明该公开算式可以解释相应数字，不表示它与独立现金分红法的差异全部由舍入造成。两者实际起止日、分红公告、增长率精度与异常处理都需核对；本诊断不能断言原平台算错。', '']
    for category, pool in report['pools'].items():
        stats = pool['statistics']
        lines += ['## '+CATEGORIES[category], '',
            f"观察{stats['observation_count']}只；共同有效{stats['common_valid_count']}只；Spearman={stats['spearman_common']}；平均绝对位次差={stats['mean_abs_rank_difference']}；前5交集{stats['top5']['overlap_count']}只。", '',
            '|代码／名称|原平台名次|本地观察集名次|位次差（原−本地）|未可比原因|', '|---|---:|---:|---:|---|']
        for row in pool['rows']:
            lines.append('|'+ '|'.join(_md(value) for value in [row['code']+' '+row['name'], row['external_rank'], row['local_rank'] if row['local_rank'] is not None else '—',
                row['delta'] if row['delta'] is not None else '—', '；'.join(row['noncomparable_reasons'])])+'|')
        displaced = sorted((row for row in pool['rows'] if row['delta'] is not None), key=lambda row: -abs(row['delta']))[:5]
        lines += ['', '### 主要位次差异的数字依据', '']
        for row in displaced:
            lines += [f"- {_md(row['code']+' '+row['name'])}：原第{row['external_rank']:g}→本地观察集第{row['local_rank']:g}，差{row['delta']:+g}。"+'；'.join(row['attribution']['explanation'])+'。']
            for audit in row['attribution']['numeric_metric_audit']:
                if audit['external_value'] is not None and audit['local_value'] is not None:
                    lines.append(f"  - {_md(audit['label'])}：原值{audit['external_value']:.8g}，本地{audit['local_value']:.8g}，本地减原值{audit['local_minus_external']:+.8g}；起点及口径仍须核对。")
        lines += ['']
    lines += ['## 可下结论的范围', '',
        '可以定位数据缺口、统计窗口及因子贡献差异，核对输出是否与声明的方法一致。本次不能认定任何一套方法未来更优；需要冻结当时可得信息并进行独立样本外检验。', '']
    (directory/'comparison.md').write_text('\n'.join(lines), encoding='utf-8')


def run(baseline_path, raw_cache, output_dir, fetch_missing=False, fetcher=None):
    baseline_bytes = Path(baseline_path).read_bytes()
    baseline = json.loads(baseline_bytes)
    as_of = date.fromisoformat(str(baseline.get('asof')))
    observations, baseline_issues = observation_set(baseline)
    reader = RawCache(raw_cache, Path(output_dir)/'raw-cache', fetch_missing, fetcher)
    fetched, load_errors = {}, {}
    for observed in observations:
        try:
            value = bond_fund_data.fetch_fund(observed['code'], reader)
            if value.get('category') != observed['category']:
                load_errors[observed['code']] = ('公开档案分类与观察池不一致：'+str(value.get('category'))
                    +'；fund_type='+str(value.get('fund_type'))+'；证据：'+str(value.get('classification_evidence') or '未核验')[:240]
                    +'；未强行改类评分')
                continue
            fetched[observed['code']] = value
        except Exception as exc:
            load_errors[observed['code']] = '原始资料未取得或未通过解析：'+str(exc)[:300]
    # Re-read only cached public originals for diagnostic reconstruction. Even
    # --fetch-missing never causes a second network request in this phase.
    replay_reader = RawCache(raw_cache, Path(output_dir)/'raw-cache', fetch_missing=False)
    replays = {}
    for observed in observations:
        url = bond_fund_data.HISTORY_URL.format(code=observed['code'])
        try:
            script = replay_reader(url)
            replays[observed['code']] = dict(audit_replay_reported_growth(script, as_of.isoformat()),
                history_source_url=url, script_sha256=hashlib.sha256(script.encode()).hexdigest())
        except Exception as exc:
            replays[observed['code']] = dict(available=False, source_formula_ann=None, error=str(exc)[:300])
    pools = {}
    for category in CATEGORIES:
        selected = [row for row in observations if row['category']==category]
        if not selected:
            continue
        ranked = bond_fund_scoring.rank_funds([fetched[row['code']] for row in selected if row['code'] in fetched],
                                             as_of=as_of.isoformat(), window_years=5)
        rows = compare_rows(selected, ranked, load_errors, replays)
        pools[category] = dict(rows=rows, statistics=pool_statistics(rows))
    report = dict(as_of=as_of.isoformat(), generated_at=datetime.now(timezone.utc).isoformat(),
        baseline=dict(path=str(Path(baseline_path)), sha256=hashlib.sha256(baseline_bytes).hexdigest(),
                      use='仅离线方法对照，不进入生产评分输入'),
        external_model_version=baseline.get('model_version'), local_method=bond_fund_scoring.METHOD,
        observation_policy='各主动池已发布前20名，按母基金去重；long_bond映射intermediate_bond；债指不参加本次主动排名对照。',
        window_years=5, fetch_missing=fetch_missing, limitations=LIMITATIONS, baseline_issues=baseline_issues,
        load_errors=load_errors, raw_sources=reader.events, pools=pools)
    write_reports(report, output_dir)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', required=True)
    parser.add_argument('--raw-cache', required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--fetch-missing', action='store_true', help='显式允许补充缺失的三类原始公开基金资料')
    args = parser.parse_args()
    report = run(args.baseline, args.raw_cache, args.output_dir, args.fetch_missing)
    print(json.dumps(dict(output_dir=str(Path(args.output_dir).resolve()),
        pools={key: value['statistics'] for key, value in report['pools'].items()}, missing_count=len(report['load_errors'])), ensure_ascii=False))


if __name__ == '__main__':
    import os
    if os.environ.get('JIEFOLIO_NETWORK','off')!='on' or 'market' not in os.environ.get('JIEFOLIO_ADAPTERS','manual,csv').split(','):
        raise SystemExit('This tool needs explicit network and market data consent.')

if __name__ == '__main__':
    main()
