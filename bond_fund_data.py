"""Read public Eastmoney fund documents without executing remote JavaScript.

Directory entries only choose candidates. Classification is verified against the
individual fund's public profile, and unsupported distributions block scoring.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from html import unescape
from html.parser import HTMLParser
import json
import math
import re
import threading
import time
import urllib.request
import urllib.error

DIRECTORY_URL = 'https://fund.eastmoney.com/js/fundcode_search.js'
HISTORY_URL = 'https://fund.eastmoney.com/pingzhongdata/{code}.js'
PROFILE_URL = 'https://fundf10.eastmoney.com/jbgk_{code}.html'
DIVIDEND_URL = 'https://fundf10.eastmoney.com/fhsp_{code}.html'
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://fund.eastmoney.com/'}
TZ = timezone(timedelta(hours=8))
HISTORY_DAYS = 2200
SHORT_TYPES = frozenset(('债券型-中短债', '债券型-短债', '短期纯债型', '短期纯债型基金'))
INTERMEDIATE_TYPES = frozenset(('债券型-长债', '中长期纯债型', '中长期纯债型基金'))
SPECIALIZED_BOND_TYPES = frozenset(('债券型-信用债', '债券型-利率债'))
FIXED_PLUS_TYPES = frozenset(('债券型-混合一级', '债券型-混合二级', '混合型-偏债'))
BOND_INDEX_TYPES = frozenset(('指数型-固收', '指数型-债券', '债券指数型', '债券指数型基金'))
_fetch_lock = threading.Lock()
_last_fetch = 0.0


def fetch_text(url):
    """Bounded public GET. No tokens, private cookies, eval, or browser state."""
    if not re.fullmatch(r'https://(?:fund\.eastmoney\.com/(?:js/fundcode_search\.js|pingzhongdata/\d{6}\.js)|fundf10\.eastmoney\.com/(?:jbgk|fhsp|zcpz)_\d{6}\.html)', url):
        # Other public source readers (e.g. bond_market) use the same fetcher.
        extra = (url == 'https://yield.chinabond.com.cn/cbweb-cbrc-web/cbrc/more'
                 or re.fullmatch(r'https://www\.csindex\.com\.cn/csindex-home/perf/indexCsiDsPe\?indexCode=(?:000300|000905|000922)&startDate=\d{8}&endDate=\d{8}', url))
        if not extra:
            raise ValueError('不支持的公开基金资料地址')
    global _last_fetch
    request = urllib.request.Request(url, headers=HEADERS)
    for attempt in range(2):
        # Public provider rate limits apply across tenant workers in this process.
        with _fetch_lock:
            delay = .4 - (time.monotonic() - _last_fetch)
            if delay > 0:
                time.sleep(delay)
            _last_fetch = time.monotonic()
        try:
            with urllib.request.urlopen(request, timeout=18) as response:
                raw = response.read(8_000_001)
                if len(raw) > 8_000_000:
                    raise ValueError('公开基金资料超过读取上限')
                expected = response.headers.get('Content-Length')
                if expected is not None and (not expected.isdigit() or int(expected) != len(raw)):
                    raise ValueError('公开基金资料响应截断，保留已有资料')
                charset = response.headers.get_content_charset() or 'utf-8'
                try:
                    return raw.decode(charset)
                except UnicodeDecodeError:
                    return raw.decode('gb18030')
        except urllib.error.HTTPError as exc:
            if exc.code not in (429, 514) or attempt:
                raise
            time.sleep(2)


def _assignment(text, name, default=None):
    match = re.search(r'\b(?:var\s+)?' + re.escape(name) + r'\s*=\s*', text)
    if not match:
        return default
    try:
        return json.JSONDecoder().raw_decode(text[match.end():])[0]
    except (ValueError, TypeError) as exc:
        raise ValueError('公开数据变量格式无效：' + name) from exc


def _text(value):
    return re.sub(r'\s+', ' ', unescape(re.sub(r'<[^>]*>', ' ', str(value)))).strip()


def _cell_raw(html, label):
    # F10 sometimes omits </td>; a following header must still end the value.
    pattern = r'<(?:th|td)\b[^>]*>\s*' + re.escape(label) + r'\s*</(?:th|td)>\s*<td\b[^>]*>(.*?)(?=</td\s*>|<th\b|<td\b|</tr\s*>)'
    match = re.search(pattern, html, re.S | re.I)
    return match[1] if match else None


def _cell(html, label):
    raw = _cell_raw(html, label)
    return _text(raw) if raw is not None else None


def _section(html, label):
    for match in re.finditer(r'<h[1-6]\b[^>]*>(.*?)</h[1-6]>(.*?)(?=<h[1-6]\b|$)', html, re.S | re.I):
        if _text(match[1]) == label:
            return _text(match[2])
    return _cell(html, label)


def _candidate_category(name, fund_type):
    if 'QDII' in (fund_type + name).upper() or any(x in fund_type + name for x in ('可转债', '美元', '港币')):
        return 'unknown'
    if fund_type in BOND_INDEX_TYPES:
        return 'bond_index'
    if fund_type in FIXED_PLUS_TYPES:
        return 'fixed_plus'
    if fund_type in SHORT_TYPES:
        return 'short_bond'
    if fund_type in INTERMEDIATE_TYPES | SPECIALIZED_BOND_TYPES:
        return 'intermediate_bond'
    # Older directory revisions only identify "债券型". Names select a pool,
    # never establish the final classification used by the ranking.
    if '债券' in fund_type:
        if '指数' in name:
            return 'bond_index'
        if any(x in name for x in ('短债', '中短债', '超短债')):
            return 'short_bond'
        if '纯债' in name:
            return 'intermediate_bond'
    return 'unknown'


def discover(fetcher=fetch_text):
    rows = _assignment(fetcher(DIRECTORY_URL), 'r')
    if not isinstance(rows, list):
        raise ValueError('基金目录未返回可识别的公开列表')
    result, seen = [], set()
    for row in rows:
        if not isinstance(row, list) or len(row) < 4:
            continue
        code, name, kind = str(row[0]), str(row[2]), str(row[3])
        if not re.fullmatch(r'\d{6}', code) or code in seen:
            continue
        category = _candidate_category(name, kind)
        if category == 'unknown':
            continue
        seen.add(code)
        result.append(dict(code=code, name=name, category=category,
                           classification_verified=False, directory_type=kind,
                           source_url=PROFILE_URL.format(code=code)))
    return result


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def _end_cell(self):
        if self.cell is not None and self.row is not None:
            self.row.append(_text(''.join(self.cell)))
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self._end_cell()
            if self.row:
                self.rows.append(self.row)
            self.row = []
        elif tag in ('th', 'td') and self.row is not None:
            self._end_cell()
            self.cell = []

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in ('th', 'td'):
            self._end_cell()
        elif tag == 'tr' and self.row is not None:
            self._end_cell()
            self.rows.append(self.row)
            self.row = None


def _parse_dividends(html):
    """Return exact cash per share keyed by ex-dividend date, never pay date."""
    parser = _Tables()
    parser.feed(html)
    header = None
    result = {}
    for row in parser.rows:
        if '除息日' in row and any('分红' in cell and ('每份' in cell or '每10份' in cell) for cell in row):
            header = row
            continue
        if header is None or len(row) != len(header):
            continue
        date_index = header.index('除息日')
        amount_index = next(i for i, value in enumerate(header) if '分红' in value and ('每份' in value or '每10份' in value))
        day = row[date_index]
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', day):
            continue
        amount = row[amount_index]
        match = re.fullmatch(r'(?:每(?P<units>10|1)份(?:基金份额)?(?:派现(?:金)?|分红)?)?\s*(?P<amount>\d+(?:\.\d+)?)\s*元?', amount)
        if not match:
            raise ValueError('分红表金额口径无法核验：' + day)
        units = int(match['units'] or (10 if '每10份' in header[amount_index] else 1))
        cash = float(match['amount']) / units
        if not math.isfinite(cash) or cash <= 0:
            raise ValueError('分红表每份金额无效')
        if day in result and abs(result[day] - cash) > 1e-12:
            raise ValueError('同一除息日分红表存在冲突')
        result[day] = cash
    if header is None:
        raise ValueError('未取得可识别的每份分红及除息日表')
    return result


def _parse_history(script, dividends=None, cutoff=None):
    series = _assignment(script, 'Data_netWorthTrend')
    if not isinstance(series, list) or not series:
        raise ValueError('未取得历史单位净值')
    points, issues, seen = [], [], {}
    for row in series:
        if not isinstance(row, dict):
            raise ValueError('历史净值记录格式无效')
        stamp, nav = row.get('x'), row.get('y')
        if isinstance(stamp, bool) or isinstance(nav, bool):
            raise ValueError('历史净值数值无效')
        try:
            stamp, nav = float(stamp), float(nav)
            if not math.isfinite(stamp) or not math.isfinite(nav) or nav <= 0:
                raise ValueError()
            day = datetime.fromtimestamp(stamp / 1000, TZ).date().isoformat()
        except (ValueError, TypeError, OSError, OverflowError):
            raise ValueError('历史净值日期或数值无效') from None
        if cutoff and day < cutoff:
            continue
        event = str(row.get('unitMoney') or '').strip()
        cash = 0.0
        event_issues_before = len(issues)
        if event:
            # Known public format: "每份派现金0.0100元". Do not infer a
            # per-share amount from per-ten-share or reinvestment/split text.
            match = re.fullmatch(r'每份(?:派现(?:金)?|分红|派发现金红利)\s*([0-9]+(?:\.[0-9]+)?)\s*元[。；;]?', event)
            if match:
                cash = float(match[1])
                if not math.isfinite(cash):
                    issues.append(day + ' 分红金额无效')
                if dividends is not None and day in dividends and abs(cash-dividends[day]) > 1e-8:
                    issues.append(day + ' 图表与分红表金额冲突')
            elif event.startswith('分红') and dividends is not None and day in dividends:
                cash = dividends[day]
            else:
                issues.append(day + ' 分红或份额折算需核验：' + event[:100])
        elif dividends is not None and day in dividends:
            # Exact ex-date table also covers a provider omitting its chart marker.
            cash = dividends[day]
        point = dict(date=day, nav=nav, cash_dividend=cash)
        if len(issues) > event_issues_before:
            point['event_verified'] = False
        if day in seen and point != seen[day]:
            raise ValueError('同一日净值记录冲突')
        seen[day] = point
    points = [seen[key] for key in sorted(seen)]
    if dividends:
        for day in dividends:
            if points and points[0]['date'] < day <= points[-1]['date'] and day not in seen:
                issues.append(day + ' 除息日缺少可核验净值')
    return points, list(dict.fromkeys(issues))


def _meaningful_tracking(value):
    if not value or any(word in value for word in ('无跟踪', '暂无', '不适用', '未跟踪', '--', '---')):
        return None
    return value


def _bond_tracking(value):
    return bool(value and '指数' in value and any(word in value for word in ('中债', '中证债', '债券', '国债', '金融债', '国开', '信用债', '存单', '短融', '中票'))
                and not any(word in value for word in ('股票', '可转债', '转债', '沪深300', '权益')))


_SCOPE_ASSETS = {
    'equity': r'股票',
    'convertible': r'可(?:转换|转)(?:公司)?债(?:券)?',
    'exchangeable': r'可交换(?:公司)?债(?:券)?',
}
_SCOPE_ASSET = '(?:' + '|'.join(_SCOPE_ASSETS.values()) + ')'
_SCOPE_NEGATIVE = re.compile(
    r'(?:不(?:直接)?(?:投资|参与|配置|持有)(?:于)?|不得(?:投资|参与|配置|持有)(?:于)?'
    r'|不能(?:投资|参与|配置|持有)(?:于)?|禁止(?:投资|参与|配置|持有)(?:于)?'
    r'|不允许(?:投资|参与|配置|持有)(?:于)?|不可(?:投资|参与|配置|持有)(?:于)?'
    r'|不包括|不包含|不含|不涉及|不属于投资范围)'
    r'[^，,。；;！？!?]*?(?=[，,。；;！？!?]|但|然而|不过|可(?:以)?(?:投资|参与)|允许(?:投资|参与)|$)')
_SCOPE_EXCEPT = re.compile(
    _SCOPE_ASSET + r'(?:\s*(?:、|及|和|与|或|以及)\s*' + _SCOPE_ASSET + r')*'
    r'\s*(?:等\s*)?(?:除外|不在投资范围内|不属于投资范围)')
_SCOPE_POSITIVE = re.compile(
    r'(?:投资(?:于)?|参与|配置|持有|包括|包含|含有|含|范围为|范围是)'
    r'[^，,。；;！？!?]{0,120}' + _SCOPE_ASSET)


def _scope_evidence(scope):
    """Extract narrow, explicit exclusions/conflicts, not a legal opinion.

    Lists naming an asset are not enough to infer permission. Negative clauses
    and ``可转债除外`` lists are removed before looking for positive permission.
    Complete verification here specifically means explicit exclusion of all
    three equity/convertible/exchangeable asset groups for a pure-bond screen.
    """
    text = _text(scope or '')
    excluded, positive = set(), text

    def remove(match):
        clause = match.group(0)
        for asset, pattern in _SCOPE_ASSETS.items():
            if re.search(pattern, clause):
                excluded.add(asset)
        return ' '

    positive = _SCOPE_NEGATIVE.sub(remove, positive)
    positive = _SCOPE_EXCEPT.sub(remove, positive)
    # A separated convertible's explicitly named pure-debt component does not
    # carry conversion rights; do not treat permission for that component as
    # permission to invest in a convertible bond as a whole.
    positive = re.sub(r'(?:可)?分离交易(?:的)?可(?:转换|转)(?:公司)?债(?:券)?'
                      r'(?:(?:中的?|的)?纯债(?:部分)?|\s*[（(]\s*纯债(?:部分)?\s*[）)])'
                      r'(?=$|[\s，,。；;、()（）]|以及|和|及|与|等)', ' ', positive)
    conflicts = [match.group(0).strip() for match in _SCOPE_POSITIVE.finditer(positive)]
    # A positive equity/convertible allocation bound also establishes exposure
    # when the asset precedes the verb, e.g. "股票投资比例不超过20%".
    for clause in re.split(r'[，,。；;！？!?]', positive):
        if not re.search(_SCOPE_ASSET, clause) or not any(x in clause for x in ('比例', '仓位', '占比')):
            continue
        if any(float(n) > 0 for n in re.findall(r'(?<![\d.])(\d+(?:\.\d+)?)\s*%', clause)):
            conflicts.append(clause.strip())
    conflict = bool(conflicts)
    verified = not conflict and set(_SCOPE_ASSETS) <= excluded
    explanation = ('投资范围明确允许股票或转债，与纯债筛选类别冲突：' + '；'.join(dict.fromkeys(conflicts))[:240]
                   if conflict else '公开投资范围明确排除股票、可转债及可交换债券'
                   if verified else '合同投资范围尚未完整核验；未同时取得股票、可转债及可交换债券的明确排除证据')
    return dict(verified=verified, conflict=conflict, excluded_assets=sorted(excluded), explanation=explanation)


def _verified_classification(name, kind, scope, tracking_index=None):
    category = _candidate_category(name, kind or '')
    if 'QDII' in (name + (kind or '')).upper() or any(word in name + (kind or '') for word in ('可转债', '美元', '港币')):
        return 'unknown', False, '不属于本版人民币短债、纯债、固收增强或债券指数范围'
    if kind in BOND_INDEX_TYPES:
        return 'bond_index', True, '第三方公开档案细分类：' + kind + '；跟踪误差及久期另需核验'
    if kind in SHORT_TYPES | INTERMEDIATE_TYPES | {'债券型'} and _bond_tracking(tracking_index):
        return 'bond_index', True, '公开档案债券类型及明确跟踪标的：' + tracking_index
    if kind in FIXED_PLUS_TYPES:
        return 'fixed_plus', True, '第三方公开档案细分类：' + kind + '；可能含股票及可转债，风险预算另行筛选'
    if kind in SPECIALIZED_BOND_TYPES:
        evidence = _scope_evidence(scope)
        if evidence['conflict']:
            return category, False, evidence['explanation']
        # These finer asset-source labels do not establish duration or pure
        # bond eligibility by themselves. Require an explicit equity exclusion
        # and a stated debt investment universe in the actual profile scope.
        debt_scope = bool(re.search(r'(?:国债|政策性金融债|金融债|企业债|公司债|信用债|中期票据|短期融资券)', scope or ''))
        if 'equity' not in evidence['excluded_assets'] or not debt_scope:
            return category, False, '第三方细分类：' + kind + '；缺少可核验的债券投资范围及股票排除证据，暂不确认纯债筛选类别'
        excerpt = re.search(r'本基金不(?:参与|投资)[^。]{0,200}', scope or '')
        detail = excerpt.group(0) if excerpt else evidence['explanation']
        return category, True, ('第三方细分类：' + kind + '；公开范围列明债券工具、明确不投资股票，未检出整体转债正向权限冲突；原文：'
                                + detail[:200] + '；仅确认债基筛选归类，实际久期与完整信用结构另需核验')
    if kind in SHORT_TYPES | INTERMEDIATE_TYPES:
        evidence = _scope_evidence(scope)
        if evidence['conflict']:
            return category, False, evidence['explanation']
        detail = ('；公开投资范围明确排除股票、可转债及可交换债券'
                  if evidence['verified'] else '；合同投资范围待核验')
        return category, True, '第三方公开档案细分类：' + kind + detail + '；实际久期、信用结构另需核验'
    return category, False, '公开档案细类型尚不足以核验该筛选类别'


def _profile_date(value):
    if not value:
        return None
    match = re.search(r'(\d{4})\s*(?:年|-)\s*(\d{1,2})\s*(?:月|-)\s*(\d{1,2})(?:日)?', value)
    if not match:
        return None
    try:
        parsed = datetime(int(match[1]), int(match[2]), int(match[3]), tzinfo=TZ).date()
    except ValueError:
        return None
    return parsed.isoformat() if parsed <= datetime.now(TZ).date() else None


def _profile_scale(value):
    if not value:
        return None
    match = re.search(r'([0-9]+(?:\.[0-9]+)?)\s*(万亿|亿|万)?元', value.replace(',', ''))
    if not match:
        return None
    amount = float(match[1]) * {'万亿': 1e12, '亿': 1e8, '万': 1e4, None: 1}[match[2]]
    return amount if math.isfinite(amount) and amount >= 0 else None


def _screening_metadata(profile, profile_url, kind, fetched_at):
    checked_at = fetched_at[:10]

    def field(value=None, as_of=None, **extra):
        return dict(value=value, as_of=as_of, source_url=profile_url, source='天天基金公开基金档案',
                    checked_at=checked_at, **extra)

    raw_manager = _cell_raw(profile, '基金经理人')
    managers = []
    if raw_manager:
        for link in re.finditer(r'<a\b[^>]*href=[\"\']([^\"\']+)[\"\'][^>]*>(.*?)</a>', raw_manager, re.S | re.I):
            name = _text(link[2])
            manager_id = re.search(r'/manager/(\d+)\.html', link[1])
            if name and name not in ('更多', '详情'):
                managers.append(dict(name=name, id=manager_id[1] if manager_id else None))
        if not managers:
            name = _text(raw_manager)
            if name and name not in ('--', '暂无', '待定'):
                managers.append(dict(name=name, id=None))
    raw_scale = _cell(profile, '净资产规模')
    scale = _profile_scale(raw_scale)
    scale_as_of = _profile_date(raw_scale)
    inception = _profile_date(_cell(profile, '成立日期/规模') or _cell(profile, '成立日期'))
    tracking = _meaningful_tracking(_cell(profile, '跟踪标的'))
    raw_status = _cell(profile, '申购状态') or _cell(profile, '交易状态')
    # An explicit labelled status only. Navigation links or absent controls do
    # not prove that a product is available to purchase.
    status = raw_status if raw_status and any(word in raw_status for word in ('开放申购', '暂停申购', '限制大额', '限大额', '限额', '封闭期', '开放期', '停止申购')) else None
    return dict(fund_type=field(kind), asset_scale=field(scale, scale_as_of, currency='CNY', unit='元'),
                inception_date=field(inception), managers=field(managers or None, tenure_verified=False),
                tracking_index=field(tracking), purchase_status=field(status),
                benchmark=field(_cell(profile, '业绩比较基准')))


def _fee(script, variable):
    value = _assignment(script, variable)
    if value is None or value == '':
        return None
    # These documented display fields are percentage points, not fractions.
    try:
        parsed = float(str(value).replace('%', ''))
    except (ValueError, TypeError):
        return None
    return parsed if math.isfinite(parsed) and 0 <= parsed <= 100 else None


def _annual_fee(profile, label):
    value = _cell(profile, label)
    if not value:
        return None
    match = re.fullmatch(r'(\d+(?:\.\d+)?)%[（(]每年[）)]', value)
    if not match:
        return None
    number = float(match[1]) / 100
    return number if math.isfinite(number) and 0 <= number <= 1 else None


def fetch_fund(code, fetcher=fetch_text, *, risk_profile=None):
    code = str(code)
    if not re.fullmatch(r'\d{6}', code):
        raise ValueError('基金代码必须为六位数字')
    script = fetcher(HISTORY_URL.format(code=code))
    profile_url = PROFILE_URL.format(code=code)
    disclosures = ['实际久期、信用结构及杠杆需核验', '申购赎回费用及限购状态需在交易渠道核对']
    try:
        profile = fetcher(profile_url)
    except Exception as exc:
        profile = ''
        disclosures.append('基金档案读取失败：' + str(exc)[:150])
    profile_code = _cell(profile, '基金代码')
    if profile_code and code not in re.findall(r'(?<!\d)\d{6}(?!\d)', profile_code):
        raise ValueError('公开档案基金代码与请求不一致')
    script_code = _assignment(script, 'fS_code')
    if script_code is not None and str(script_code) != code:
        raise ValueError('历史净值代码与请求不一致')
    name = _assignment(script, 'fS_name') or _cell(profile, '基金简称')
    if not isinstance(name, str) or not name.strip():
        raise ValueError('基金名称未取得')
    kind = _cell(profile, '基金类型')
    scope = _section(profile, '投资范围')
    fetched_at = datetime.now(TZ).isoformat(timespec='seconds')
    metadata = _screening_metadata(profile, profile_url, kind, fetched_at)
    tracking_index = metadata['tracking_index']['value']
    category, verified, evidence = _verified_classification(name, kind, scope, tracking_index)
    scope_check = _scope_evidence(scope)
    is_pure_category = category in ('short_bond', 'intermediate_bond')
    scope_verified = bool(is_pure_category and scope_check['verified'])
    scope_conflict = bool(is_pure_category and scope_check['conflict'])
    unknown_flags = []
    if not scope_verified:
        unknown_flags.append('investment_scope_unverified')
        disclosures.append('第三方细分类用于分池；合同投资范围待核验，未据此证明实际久期、信用质量或安全性')
    if scope_conflict:
        unknown_flags.append('classification_scope_conflict')
    # These four pools are restricted to domestic RMB funds. QDII/currency
    # share classes are never promoted to CNY merely because a price exists.
    is_foreign = any(x in name + (kind or '') for x in ('QDII', '美元', '港币', '人民币对冲'))
    currency = None if is_foreign else 'CNY'
    if currency is None:
        verified = False
        disclosures.append('币种或跨境投资范围不属于本版人民币债基筛选范围')
    if not verified:
        unknown_flags.append('classification_unverified')
        disclosures.append(evidence)
    if any(word in name for word in ('定开', '定期开放', '持有', '封闭')):
        disclosures.append('产品名称包含定开／持有／封闭期限，须核对开放期或最低持有期，不能视作随时可赎')
    # Five-year screening requires a longer real-history window. Keep a
    # calendar buffer, but do not let an unsupported decade-old split invalidate
    # returns computed entirely after that event.
    cutoff = (datetime.now(TZ).date() - timedelta(days=HISTORY_DAYS)).isoformat()
    raw_points = _assignment(script, 'Data_netWorthTrend', [])
    needs_dividend_table = any(isinstance(row, dict) and str(row.get('unitMoney') or '').startswith('分红')
                               for row in raw_points if isinstance(row, dict) and
                               isinstance(row.get('x'), (int, float)) and
                               datetime.fromtimestamp(row['x']/1000, TZ).date().isoformat() >= cutoff)
    dividends = None
    if needs_dividend_table:
        try:
            dividends = _parse_dividends(fetcher(DIVIDEND_URL.format(code=code)))
        except Exception as exc:
            disclosures.append('分红表未取得：' + str(exc)[:150])
    points, issues = _parse_history(script, dividends, cutoff)
    base_name = re.sub(r'(?:[AC](?:类)?|[（(][AC]类?[）)])$', '', name.replace(' ', ''))
    fees = dict(purchase_rate_percent=_fee(script, 'fund_sourceRate'),
                purchase_discount_rate_percent=_fee(script, 'fund_Rate'),
                source_url=HISTORY_URL.format(code=code),
                note='公开页面申购费率及已取得的年费率仅供核对；实际渠道申购与持有期赎回费用另核对')
    for key, label in [('management', '管理费率'), ('custody', '托管费率'), ('sales_service', '销售服务费率')]:
        value = _annual_fee(profile, label)
        if value is not None:
            fees[key] = value
    fees['annual_source_url'] = profile_url
    import fund_risk
    risk = fund_risk.unavailable(code, '基金身份依据不足，暂不读取实际资产配置', fetched_at)
    if fund_risk.reusable(risk_profile, code, fetched_at):
        import copy
        risk = copy.deepcopy(risk_profile)
    elif str(script_code or '') == code or profile_code and code in re.findall(r'(?<!\d)\d{6}(?!\d)', profile_code):
        try:
            risk = fund_risk.parse(fetcher(fund_risk.URL.format(code=code)), code, fetched_at)
        except Exception:
            risk = fund_risk.unavailable(code, '实际资产配置页暂不可读取，历史表现计算不受此项缺口影响', fetched_at)
    return dict(code=code, name=name.strip(), base_name=base_name, family_key=base_name,
                category=category, classification_verified=verified,
                classification_evidence=evidence, fund_type=kind, investment_scope=scope,
                scope_verified=scope_verified, scope_conflict=scope_conflict,
                scope_evidence=scope_check['explanation'] if is_pure_category else '本类别合同投资范围另需核验，不作纯债排除证明',
                unknown_flags=unknown_flags,
                screening_metadata=metadata, risk_profile=risk,
                asset_scale=metadata['asset_scale']['value'], scale_as_of=metadata['asset_scale']['as_of'],
                inception_date=metadata['inception_date']['value'],
                manager='、'.join(row['name'] for row in metadata['managers']['value']) if metadata['managers']['value'] else None,
                management_company=_cell(profile, '基金管理人'),
                managers=metadata['managers']['value'], tracking_index=tracking_index,
                currency=currency, nav_history=points, adjustment_verified=not issues,
                dividend_adjustment_verified=not issues, history_issues=issues,
                fees=fees, purchase_status=metadata['purchase_status']['value'],
                source='东方财富·天天基金公开档案及历史净值（非官方授权接口）',
                source_url=profile_url, history_source_url=HISTORY_URL.format(code=code),
                dividend_source_url=DIVIDEND_URL.format(code=code) if dividends is not None else None,
                history_window_note=f'保留最近{HISTORY_DAYS}日真实净值，不填补缺失；更早分红或拆分不影响此后窗口内回报',
                fetched_at=fetched_at,
                disclosures=disclosures)
