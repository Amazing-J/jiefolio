"""Public ChinaBond curve snapshot, kept separate from fund performance ranks."""
from datetime import date
from html.parser import HTMLParser
import math
import re

SOURCE_URL = 'https://yield.chinabond.com.cn/cbweb-cbrc-web/cbrc/more'


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag in ('td', 'th') and self.row is not None:
            self.cell = []

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            self.row.append(''.join(self.cell).strip())
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row, self.cell = None, None


def parse_curve(html, as_of=None):
    """Read only the explicitly dated, tenor-labelled public table."""
    at = date.fromisoformat(str(as_of or date.today()))
    parser = _Tables()
    parser.feed(html)
    header = next((r for r in parser.rows if r and re.fullmatch(r'\d{4}-\d{2}-\d{2}\s*\(%\)', r[0])), None)
    if not header:
        raise ValueError('中债页面缺少带日期的期限表，未猜测曲线数据')
    dt = date.fromisoformat(header[0][:10])
    if dt > at:
        raise ValueError('中债数据日期在未来，未采用')
    tenors = [re.sub(r'\s+', '', x) for x in header[1:]]
    curves = {}
    names = {'government': ('ChinaBond Government Bond Yield Curve', '中债国债收益率曲线'),
             'credit': ('ChinaBond CP&Note Yield Curve (AAA)', '中债中短期票据收益率曲线(AAA)', '中债中短期票据收益率曲线（AAA）')}
    for row in parser.rows:
        if len(row) != len(header):
            continue
        key = next((k for k, choices in names.items() if row[0] in choices), None)
        if not key:
            continue
        values = {}
        for tenor, raw in zip(tenors, row[1:]):
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                raise ValueError('中债期限数据包含非数值，未采用') from None
            if not math.isfinite(value) or not -5 <= value <= 30:
                raise ValueError('中债收益率超出可核验范围')
            values[tenor] = value
        curves[key] = values
    gov = curves.get('government', {})
    if not {'1年', '10年'} <= gov.keys():
        raise ValueError('中债国债1年及10年期限数据不完整')
    spread = (gov['10年'] - gov['1年']) * 100
    items = [dict(label=f'{tenor}国债', value=gov[tenor], unit='%', note='到期收益率，非基金未来回报')
             for tenor in ('1年', '3年', '10年', '30年') if tenor in gov]
    items.append(dict(label='10年－1年期限利差', value=round(spread, 4), unit='bp', note='期限补偿参考，不代表利率走势预测'))
    credit = curves.get('credit', {})
    if '3年' in gov and '3年' in credit:
        items.append(dict(label='AAA票据－国债（3年）', value=round((credit['3年'] - gov['3年']) * 100, 4), unit='bp',
                          note='同期限利差参考，包含信用及流动性等补偿；不是该基金信用利差'))
    return dict(available=True, date=dt.isoformat(), source='中央国债登记结算有限责任公司 · 中债公开曲线', source_url=SOURCE_URL,
                items=items, curves=curves, stale=(at-dt).days > 7,
                note=f'10年与1年国债利差 {spread:.2f}bp。较长期限的额外收益需与利率波动风险一起看；当前快照不能单独给出买卖信号。中长期纯债分类不等于超长久期。', error='')


def unavailable(error='债市曲线尚未更新'):
    return dict(available=False, date=None, source='中债公开曲线', source_url=SOURCE_URL,
                items=[], note='更新后显示国债收益率与同期限利差，数据不足时保留缺口。', error=error)
