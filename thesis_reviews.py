"""User-written thesis reviews frozen against this Store's current evidence.

Only this module's review table is written. Citations describe available sources;
an unverified announcement index is never promoted into a verified document.
"""
from datetime import date, datetime
import hashlib
import json
import math
import re
import uuid

from connectors import canonical, market_currency
from portfolio_tools import now, today
from stock_financial_review import _day, _url

VERSION = 'thesis-review-v1'
STATUSES = frozenset(('supported', 'needs_review', 'insufficient'))
FIELDS = ('revenue', 'net_income', 'operating_cash_flow', 'capital_expenditure', 'operating_income')


def init_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS stock_thesis_reviews(
        id TEXT PRIMARY KEY,symbol TEXT NOT NULL,currency TEXT NOT NULL,
        created_at TEXT NOT NULL,data TEXT NOT NULL)''')
    db.execute('''CREATE INDEX IF NOT EXISTS stock_thesis_reviews_subject
        ON stock_thesis_reviews(symbol,currency,created_at)''')


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def _identity(symbol, currency):
    if not isinstance(symbol, str) or currency not in ('CNY', 'HKD', 'USD'):
        raise ValueError('复核的证券代码或币种无效')
    symbol = canonical(symbol, currency)
    if not re.fullmatch(r'[A-Z0-9^=._-]{1,35}', symbol) or market_currency(symbol) != currency:
        raise ValueError('复核证券代码与市场币种不符')
    return symbol, currency


def _number(value):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _published(value, at):
    if not isinstance(value, str):
        return None
    day = _day(value[:10])
    return day.isoformat() if day and day <= at else None


def _citation(record, *, kind, symbol, subject_currency, at, event=False):
    if not isinstance(record, dict):
        return None
    declared = record.get('symbol')
    if declared is not None and declared != symbol:
        return None
    if event and (declared != symbol or record.get('currency') not in (None, subject_currency)):
        return None
    source = _text(record.get('source'))
    link = _url(record.get('source_url') or record.get('url'))
    published = _published(record.get('published_at') or (record.get('date') if event else None), at)
    if not source or not link or not published:
        return None
    start, end = _day(record.get('period_start')), _day(record.get('period_end'))
    if record.get('period_start') is not None and not start:
        return None
    if record.get('period_end') is not None and not end:
        return None
    if (start and end and start > end) or (end and end > _day(published)):
        return None
    result = dict(kind=kind, symbol=symbol, subject_currency=subject_currency,
                  source=source, source_url=link, published_at=published)
    for key in ('period_start', 'period_end', 'period_type', 'currency', 'unit', 'scope',
                'net_income_definition', 'provider_field', 'definition', 'title',
                'announcement_id', 'discovery_source', 'discovery_kind', 'date', 'timestamp'):
        value = _text(record.get(key))
        if value is not None:
            result[key] = value
    for key in ('original_verified', 'document_verified', 'pdf_verified'):
        if isinstance(record.get(key), bool):
            result[key] = record[key]
    for key in ('original_url', 'pdf_url', 'document_url', 'discovery_url', 'unit_reference_url'):
        value = _url(record.get(key))
        if value:
            result[key] = value
    value = _number(record.get('value'))
    if value is not None:
        result['value'] = value
    return result


def _with_id(citation):
    encoded = json.dumps(citation, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':'), allow_nan=False).encode('utf-8')
    return dict(id='ev_'+hashlib.sha256(encoded).hexdigest(), **citation)


def evidence_options(research):
    """Qualified, deterministic citations from raw cached research only.

    No document fetches or content parsing occur. Statement field citations keep
    their own source/date metadata; a report date is not a publication date.
    """
    if not isinstance(research, dict):
        return []
    try:
        symbol, currency = _identity(research.get('symbol'), research.get('currency'))
    except ValueError:
        return []
    if research.get('symbol') != symbol:
        return []
    at = date.fromisoformat(today())
    options = []
    financials = research.get('financials')
    financials = financials if isinstance(financials, dict) else {}
    reports = financials.get('reports')
    for report in reports[:100] if isinstance(reports, list) else []:
        if not isinstance(report, dict) or not _day(report.get('period_end')):
            continue
        citation = _citation(report, kind='financial_report', symbol=symbol, subject_currency=currency, at=at)
        if citation:
            # A report-level citation points to the report. Individual amounts
            # are separate options with their own authoritative field owners.
            options.append(citation)
        owners = report.get('field_evidence')
        if owners is not None and not isinstance(owners, dict):
            continue
        for field in FIELDS:
            value = _number(report.get(field))
            if value is None:
                continue
            owner = owners.get(field) if owners is not None else dict(report, value=value)
            if not isinstance(owner, dict) or _number(owner.get('value')) != value:
                continue
            if any(owner.get(key) != report.get(key) for key in ('period_end', 'currency', 'unit')):
                continue
            if any(report.get(key) is not None and owner.get(key) != report[key]
                   for key in ('period_start', 'period_type', 'scope')):
                continue
            if (field == 'net_income' and report.get('net_income_definition') is not None
                    and owner.get('net_income_definition') != report['net_income_definition']):
                continue
            field_citation = _citation(owner, kind='financial_metric', symbol=symbol,
                                       subject_currency=currency, at=at)
            if field_citation and field_citation.get('unit') == 'currency_units':
                field_citation.update(metric=field, value=value)
                options.append(field_citation)
                if citation:
                    citation.setdefault('metrics', []).append(dict(field_citation))
    events = research.get('events')
    for event in events[:100] if isinstance(events, list) else []:
        kind = event.get('kind', 'event') if isinstance(event, dict) else 'event'
        citation = _citation(event, kind=kind if isinstance(kind, str) else 'event',
                             symbol=symbol, subject_currency=currency, at=at, event=True)
        if citation:
            options.append(citation)
    references = research.get('evidence')
    for record in references[:100] if isinstance(references, list) else []:
        kind = record.get('kind', 'source_evidence') if isinstance(record, dict) else 'source_evidence'
        citation = _citation(record, kind=kind if isinstance(kind, str) else 'source_evidence',
                             symbol=symbol, subject_currency=currency, at=at)
        if citation:
            options.append(citation)
    by_id = {}
    for citation in options:
        item = _with_id(citation)
        by_id[item['id']] = item
    return sorted(by_id.values(), key=lambda r: (r['published_at'], r.get('period_end', ''), r['id']), reverse=True)[:128]


def _context(research, updated_at, cache_error):
    quote = research.get('quote')
    quote = quote if isinstance(quote, dict) else {}
    quote_date = _text(quote.get('date'))
    if not _day(quote_date):
        quote_date = None
    financials = research.get('financials')
    reports = financials.get('reports', []) if isinstance(financials, dict) else []
    reports = reports if isinstance(reports, list) else []
    periods = sorted({_text(r.get('period_end')) for r in reports if isinstance(r, dict)
                      and _day(r.get('period_end'))})
    publications = sorted({_text(r.get('published_at')) for r in reports if isinstance(r, dict)
                           and _day(r.get('published_at'))})
    history = research.get('history')
    history = history if isinstance(history, list) else []
    history_dates = [r['date'] for r in history if isinstance(r, dict) and _day(r.get('date'))]
    return dict(research_updated_at=updated_at, cache_error=cache_error or '',
                quote_date=quote_date, history_date=max(history_dates) if history_dates else None,
                report_dates=periods, report_publication_dates=publications)


def save(store, data):
    if not isinstance(data, dict) or set(data)-{'symbol', 'currency', 'status', 'note', 'evidence_ids'}:
        raise ValueError('人工复核参数无效')
    symbol, currency = _identity(data.get('symbol'), data.get('currency'))
    status, note, selected = data.get('status'), data.get('note'), data.get('evidence_ids')
    if not isinstance(status, str) or status not in STATUSES:
        raise ValueError('请选择支持原理由、需要复核或证据不足')
    if not isinstance(note, str) or not note.strip() or len(note) > 2000:
        raise ValueError('请填写1至2000字的人工复核说明')
    if (not isinstance(selected, list) or not 1 <= len(selected) <= 12
            or any(not isinstance(item, str) for item in selected) or len(set(selected)) != len(selected)):
        raise ValueError('请选择1至12条不同的当前证据')
    with store.db() as db:
        init_schema(db)
        db.execute('BEGIN IMMEDIATE')
        cached = db.execute('SELECT data,updated_at,error FROM stock_research_cache WHERE symbol=? AND currency=?',
                            (symbol, currency)).fetchone()
        if cached is None:
            raise ValueError('当前账本尚无该证券的研究缓存，无法冻结复核证据')
        try:
            research = json.loads(cached['data'])
        except (ValueError, TypeError):
            raise ValueError('当前研究缓存无法读取') from None
        if not isinstance(research, dict) or research.get('symbol') != symbol or research.get('currency') != currency:
            raise ValueError('当前研究缓存证券身份不匹配')
        available = {item['id']: item for item in evidence_options(research)}
        if any(key not in available for key in selected):
            raise ValueError('所选证据已变化或不属于当前证券，请重新读取后选择')
        original = db.execute('SELECT * FROM stock_research_notes WHERE symbol=? AND currency=?',
                              (symbol, currency)).fetchone()
        try:
            conditions = json.loads(original['conditions']) if original else {}
        except (ValueError, TypeError):
            raise ValueError('原关注理由的观察条件无法读取') from None
        if not isinstance(conditions, dict):
            raise ValueError('原关注理由的观察条件结构无效')
        original_thesis = dict(text=original['thesis'] if original else '',
            review_date=original['review_date'] if original else '', conditions=conditions,
            updated_at=original['updated_at'] if original else None)
        review = dict(version=VERSION, id=uuid.uuid4().hex, symbol=symbol, currency=currency,
            created_at=now(), status=status, note=note.strip(), judgment_source='user',
            original_reason=original_thesis['text'], original_thesis=original_thesis,
            evidence_ids=list(selected), evidence=[available[key] for key in selected],
            data_context=_context(research, cached['updated_at'], cached['error']))
        encoded = json.dumps(review, ensure_ascii=False, allow_nan=False)
        db.execute('INSERT INTO stock_thesis_reviews VALUES(?,?,?,?,?)',
                   (review['id'], symbol, currency, review['created_at'], encoded))
    return dict(ok=True, review=review)


def list_reviews(store, symbol, currency, limit=10):
    symbol, currency = _identity(symbol, currency)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 50:
        raise ValueError('人工复核历史条数需为1至50')
    with store.db() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='stock_thesis_reviews'").fetchone()
        if not exists:
            return []
        rows = db.execute('SELECT id,data FROM stock_thesis_reviews WHERE symbol=? AND currency=? '
                          'ORDER BY created_at DESC,rowid DESC LIMIT ?', (symbol, currency, limit)).fetchall()
    result = []
    for row in rows:
        try:
            item = json.loads(row['data'])
        except (ValueError, TypeError):
            continue
        if (isinstance(item, dict) and item.get('id') == row['id']
                and item.get('symbol') == symbol and item.get('currency') == currency):
            result.append(item)
    return result
