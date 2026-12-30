"""Read-only monthly attribution. Original ledger-based reviews remain independent."""
import calendar
from collections import defaultdict
from datetime import date, timedelta
import json
import math
import re

from collection_workflow import payroll_summary
from portfolio_tools import month_id
from provident_interest import _identified as identified_provident_fund
from wealth_reports import (attribution_result, historical_rate, pending_closes,
                            unavailable_attribution)


DEFAULTS = dict.fromkeys(("bank_wealth_yield_percent","bond_yield_percent","cash_yield_percent"))
FIXED = ("bank_wealth", "bond", "cash")
GROUPS = ("equity", *FIXED, "provident_fund", "other_restricted", "other")
EQUITY = {"equity", "stocks", "dividend", "global_index", "nasdaq100", "sp500", "other_index", "active_equity"}


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _index(month):
    year, m = map(int, month_id(month).split("-"))
    return year * 12 + m - 1


def _month(index):
    return f"{index // 12:04d}-{index % 12 + 1:02d}"


def _group(p):
    cls, group = p.get("asset_class"), p.get("exposure_group")
    if cls == "liability":
        return "other"
    if cls == "restricted" or group == "restricted":
        return "provident_fund" if identified_provident_fund(p) else "other_restricted"
    for key in (group, cls):
        if key in ("short_bond", "bond", "long_bond"):
            return "bond"
        if key in ("cash", "money_market", "cash_management", "reverse_repo"):
            return "cash"
        if key in ("wealth", "bank_wealth"):
            return "bank_wealth"
        if key in EQUITY:
            return "equity"
        if key in ("gold", "multi_asset"):
            return "other"
    return "other"


def _anchor(day, total, details, source, archive_id=None, allocation_total=None):
    """Reject partial valuations. Category-only history has no security-level P&L."""
    try:
        if date.fromisoformat(day).isoformat() != day:
            return None
    except ValueError:
        return None
    if not _number(total) or not isinstance(details, dict) or details.get("valuation_complete") is False:
        return None
    positions = details.get("positions") or []
    groups = dict.fromkeys(GROUPS, 0.0)
    accounts, securities = {}, {}
    if not isinstance(positions, list):
        return None
    for p in positions:
        if (not isinstance(p, dict) or not _number(p.get("base_value")) or p.get("missing_fx")
                or p.get("missing_price") or not _number(p.get("quantity", 0))):
            return None
        value = p["base_value"]
        groups[_group(p)] += value
        aid = p.get("account_id") or p.get("account") or "未分账户"
        account = accounts.setdefault(aid, {"name": p.get("account") or "未分账户", "value": 0})
        account["value"] += value
        if p.get("id"):
            if p["id"] in securities:
                return None
            securities[p["id"]] = p
    if positions and not math.isclose(sum(groups.values()), total, rel_tol=1e-8, abs_tol=.02):
        return None
    if not positions:
        exposure = details.get("exposure_allocation")
        values = (exposure.get("values") if isinstance(exposure, dict) else None) or details.get("categories") or {}
        if not isinstance(values, dict) or not all(_number(x) for x in values.values()):
            return None
        for key, value in values.items():
            groups[_group({"asset_class": key})] += value
        remainder = total - sum(groups.values())
        if "restricted" not in values and abs(remainder) > .02:
            # Legacy allocation excludes restricted balances. Treat the residual
            # as unclassified, never label the entire gap as a housing fund.
            if _number(allocation_total) and 0 < allocation_total <= total:
                groups["other_restricted"] = total - allocation_total
                remainder -= groups["other_restricted"]
            else:
                groups["provident_fund"] = None
        groups["other"] += remainder
    pf = groups["provident_fund"]
    return dict(date=day, total=total, source=source, archive_id=archive_id, groups=groups,
                provident_fund_total=pf, investable=total-pf-groups["other_restricted"] if pf is not None else None,
                accounts=accounts, securities=securities, partial=len(securities) != len(positions) or not positions,
                fx=details.get("fx") if isinstance(details.get("fx"), dict) else {})


def _decode(raw):
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (TypeError, ValueError):
        return None


def _read(db, first, end, today, live):
    """Read newest valid version per month and a separate 30-calendar-day series."""
    anchors, payroll, daily = {}, {}, {}
    cutoff = (date.fromisoformat(today) - timedelta(days=29)).isoformat()
    for row in db.execute("SELECT * FROM monthly_archives WHERE month BETWEEN ? AND ? ORDER BY month,version DESC",
                          (first, end)):
        m, day = row["month"], row["snapshot_date"]
        if m in anchors or day[:7] != m or day > today:
            continue
        report = _decode(row["payload"])
        if not report or report.get("month", m) != m or report.get("snapshot_date", day) != day:
            continue
        point = _anchor(day, report.get("end_total"), report.get("end_details", {}), "archive", row["id"],
                        report.get("allocation_total"))
        if not point:
            continue
        if m not in payroll and isinstance(report.get("confirmation"), dict):
            payroll[m] = report["confirmation"].get("payroll") or {}
        if m == today[:7] and int(day[-2:]) != calendar.monthrange(int(day[:4]), int(day[5:7]))[1]:
            continue  # A mid-month freeze does not displace today's live valuation.
        anchors[m] = point
    for row in db.execute("""SELECT date,total,allocation_total,details FROM snapshots
                             WHERE (date BETWEEN ? AND ? OR date BETWEEN ? AND ?) ORDER BY date DESC""",
                          (first+"-01", min(end+"-31", today), cutoff, today)):
        day = row["date"]
        m = day[:7]
        if day < cutoff and m in anchors:
            continue
        point = _anchor(day, row["total"], _decode(row["details"]), "snapshot",
                        allocation_total=row["allocation_total"])
        if point:
            if first <= m <= end:
                anchors.setdefault(m, point)
            if day >= cutoff:
                daily[day] = point
    if live:
        daily[today] = live
        if first <= today[:7] <= end and anchors.get(today[:7], {}).get("source") != "archive":
            anchors[today[:7]] = live
    return anchors, payroll, [dict(date=d, total=p["total"], investable=p["investable"]) for d, p in sorted(daily.items())]


def _salary(payroll, entries):
    # A payroll receipt may also have generated a record-only income entry.
    amount = payroll_summary(payroll)["cash_received"]
    if _number(amount):
        return amount
    wages = [e["base_flow"] for e in entries if e["kind"] == "income" and
             re.search(r"工资|薪资|薪酬|月薪|发薪|salary|payroll", e["note"], re.I)]
    return sum(wages) if wages else None


def _fx(point, currency):
    return historical_rate(point, currency)


def _pnl(old, new, trades, close):
    """Use actual booked trade cash first. Never use released book cost as sale proceeds."""
    opening, ending = old.get("base_value", 0), new.get("base_value", 0)
    q0, q1 = old.get("quantity", 0), new.get("quantity", 0)
    if any(p.get("amount_only") or p.get("is_snapshot") for p in (old, new)):
        return 0, True
    if trades and all(_number(t.get("quantity")) and _number(t.get("cny")) for t in trades):
        quantity = sum(t["direction"]*t["quantity"] for t in trades)
        if math.isclose(q1-q0, quantity, abs_tol=1e-8):
            return ending - opening - sum(t["direction"]*t["cny"] for t in trades), False
    if q0 == q1 and q0 > 0:
        return ending - opening, bool(trades)
    if q1 > q0 and not new.get("employer_grant") and not new.get("cost_basis_is_estimate"):
        before, after = old.get("cost_basis", 0 if not old else None), new.get("cost_basis")
        rate = _fx(close, new.get("currency", "CNY"))
        if _number(before) and _number(after) and after > before and rate:
            return ending - opening - (after-before)*rate, True
    # Without a fill price, mark only shares held at both ends. Entries/exits
    # and grants without a trustworthy basis contribute no assumed price gain.
    if q0 > 0 and q1 > 0:
        return min(q0, q1)*(ending/q1 - opening/q0), True
    return 0, True


def _attribution(start, close, entries, rates):
    trades, interest = defaultdict(list), defaultdict(float)
    dividends, contributions = [], []
    estimated = start["partial"] or close["partial"]
    split_ok = not estimated
    parts = defaultdict(lambda: dict(price_return_cny=0., dividend_return_cny=0., fx_return_cny=0.))
    # Panorama historically accrues yield only on fixed sleeves. Report
    # currency translation separately without rewriting its savings or rates.
    additional_fx = 0.
    for point in (start, close):
        for p in point["securities"].values():
            currency = p.get("currency")
            if not _fx(start, currency) or not _fx(close, currency) or p.get("estimated"):
                split_ok = False
            elif _group(p) not in ("provident_fund", "other_restricted"):
                part = parts[currency]
                if point is start and _group(p) != "equity":
                    opening_rate = _fx(start, currency)
                    movement = p["base_value"]/opening_rate * (_fx(close, currency) - opening_rate)
                    part["fx_return_cny"] += movement
                    additional_fx += movement
    for e in entries:
        if e["date"] > close["date"]:
            continue
        pid = e.get("position_id")
        security = close["securities"].get(pid) or start["securities"].get(pid)
        amount = e.get("base_amount")
        currency = e.get("currency")
        # External flows use the signed booked amount even when the balance
        # was updated separately. Only internal trades need a matching cash
        # sleeve to offset FX already attributed to the equity position.
        cash_id = e.get("cash_position_id")
        cash = start["securities"].get(cash_id) or close["securities"].get(cash_id)
        external = e["kind"] in ("income", "expense")
        linked_trade = cash and e["kind"] in ("buy", "sell") and security and _group(security) == "equity"
        if currency != "CNY" and (external or e["kind"] == "dividend" or linked_trade or (cash and e["kind"] == "fee")):
            booked = e.get("base_flow") if external else amount
            native = e.get("amount")
            if ((cash and cash.get("currency") != currency) or not _number(booked) or not _number(native)
                    or not _fx(start, currency) or not _fx(close, currency)):
                split_ok = False
            else:
                if external:
                    native = math.copysign(native, booked)
                elif e["kind"] in ("buy", "fee"):
                    native, booked = -native, -booked
                movement = native*_fx(close, currency) - booked
                parts[currency]["fx_return_cny"] += movement
                additional_fx += movement
        if e["kind"] == "fee":
            if _number(amount):
                parts[currency]["cost_return_cny"] = parts[currency].get("cost_return_cny",0.) - amount
            else:
                split_ok=False
                estimated=True
            continue
        if e["kind"] not in ("buy", "sell", "dividend"):
            continue
        if not _fx(start, currency) or not _fx(close, currency):
            split_ok = False
        if not _number(amount):
            if currency != "CNY":
                split_ok = False
            rate = _fx(close, e["currency"])
            amount = e["amount"]*rate if rate else None
            estimated = True
        if e["kind"] != "dividend":
            trades[pid].append(dict(e, cny=amount, direction=1 if e["kind"] == "buy" else -1))
            continue
        group = _group(security) if security else "equity"
        if not security and "利息" in e["note"]:
            group = "bond" if "债" in e["note"] else "bank_wealth" if "理财" in e["note"] else "cash"
        if group in (*FIXED, "equity") and amount is not None and _fx(close, currency):
            parts[currency]["dividend_return_cny"] += amount
        if group in FIXED and amount is not None:
            interest[group] += amount
        elif group == "equity":
            dividends.append(dict(date=e["date"], name=security.get("name") if security else "到账分红", amount=amount))
    for pid in sorted(start["securities"].keys() | close["securities"].keys()):
        old, new = start["securities"].get(pid, {}), close["securities"].get(pid, {})
        if _group(new or old) != "equity":
            continue
        if (not old and start["partial"]) or (not new and close["partial"]):
            # First appearance of detail is not evidence of a new purchase.
            continue
        value, approx = _pnl(old, new, trades[pid], close)
        estimated |= approx
        # Replay the same P&L rule at constant closing FX. Only equity
        # mark-to-market is included by this model. Fixed sleeves use yields.
        currency = (new or old).get("currency")
        if old.get("currency", currency) != currency or any(t["currency"] != currency for t in trades[pid]):
            split_ok = False
        if split_ok:
            ratio = _fx(close, currency) / _fx(start, currency)
            rebased = dict(old, base_value=old["base_value"]*ratio) if old else {}
            fills = [dict(t, cny=t["amount"]*_fx(close, currency)) for t in trades[pid]]
            local, _ = _pnl(rebased, new, fills, close)
            parts[currency]["price_return_cny"] += local
            parts[currency]["fx_return_cny"] += value - local
        contributions.append(dict(name=(new or old).get("name"), amount=value, estimated=approx))
    contributions.sort(key=lambda x: -abs(x["amount"]))
    equity = sum(c["amount"] for c in contributions) + sum(d["amount"] or 0 for d in dividends)
    fixed = {k: interest[k] if k in interest else
             (start["groups"][k]+close["groups"][k])/2*(rates[k+"_yield_percent"] or 0)/1200 for k in FIXED}
    if split_ok:
        for point in (start, close):
            for p in point["securities"].values():
                group = _group(p)
                if group in FIXED and group not in interest:
                    parts[p["currency"]]["dividend_return_cny"] += p["base_value"]*(rates[group+"_yield_percent"] or 0)/2400
    split = unavailable_attribution()
    if split_ok:
        estimated_interest = any(k not in interest and fixed[k] for k in FIXED)
        split = attribution_result([parts], estimated=estimated or estimated_interest or bool(additional_fx))
        split["additional_fx_cny"] = additional_fx
        split["realized_interest_cny"]=sum(interest.values())
        split["cash_dividends_cny"]=sum(row["amount"] or 0 for row in dividends)
    missing_rates = [k for k in FIXED if k not in interest and rates[k+"_yield_percent"] is None and (start["groups"][k] or close["groups"][k])]
    if missing_rates:
        split["estimated"]=True
    return dict(missing_yields=missing_rates,return_attribution=split, equity_return=equity, estimated=estimated or bool(missing_rates), contributions=contributions, dividends=dividends,
                bank_wealth_return=fixed["bank_wealth"], bond_return=fixed["bond"], cash_return=fixed["cash"],
                fixed_cash_return=sum(fixed.values()), recorded_interest=list(interest),
                total_investment_return=equity+sum(fixed.values())+sum(item.get("cost_return_cny",0.) for item in parts.values()))


def _changes(start, end):
    prior = start["accounts"] if start else {}
    current = end["accounts"]
    changes = []
    for key in sorted(prior.keys() | current.keys()):
        before = prior.get(key, {}).get("value", 0) if prior else None
        after = current.get(key, {}).get("value", 0) if current else None
        changes.append(dict(name=(current.get(key) or prior[key])["name"], start=before, end=after,
                            delta=after-before if before is not None and after is not None else None))
    return changes


METRICS = ("investable_delta", "provident_fund_delta", "other_restricted_delta", "equity_return", "bank_wealth_return",
           "bond_return", "cash_return", "fixed_cash_return", "total_investment_return", "net_savings")


def _row(m, start, close, salary, entries, rates, current, pending):
    row = dict.fromkeys((*METRICS, "total", "investable", "provident_fund_total", "implied_expense", "monthly_return"))
    row.update(return_attribution=unavailable_attribution(), month=m, salary_income=salary, status="in_progress" if current else "missing")
    if not close:
        return row
    row.update({k: close[k] for k in ("date", "source", "archive_id", "total", "investable", "groups", "provident_fund_total")})
    row.update(accounts=_changes(start, close), opening_groups=start["groups"] if start else None,
               estimated=close["partial"])
    if start:
        detail = _attribution(start, close, entries, rates)
        row.update(contributions=detail["contributions"], dividends=detail["dividends"])
    if current:
        return row
    if pending or close["investable"] is None:
        row.update(status="incomplete")
        return row
    if not start or start["investable"] is None:
        row.update(status="baseline")
        return row
    row.update(detail)
    delta = close["investable"] - start["investable"]
    savings = delta - row["total_investment_return"]
    capital = start["investable"] + savings/2
    row.update(status="aligned", investable_delta=delta, start_investable=start["investable"],
               provident_fund_delta=close["provident_fund_total"]-start["provident_fund_total"],
               other_restricted_delta=close["groups"]["other_restricted"]-start["groups"]["other_restricted"],
               net_savings=savings, implied_expense=salary-savings if salary is not None else None,
               capital=capital, monthly_return=row["total_investment_return"]/capital if capital > 0 else None)
    return row


def _summary(rows):
    aligned = [r for r in rows if r["status"] == "aligned"]
    salaries = [r["salary_income"] for r in rows if r["salary_income"] is not None]
    rates = [r["monthly_return"] for r in aligned if r["monthly_return"] is not None]
    summary = {k: sum(r[k] for r in aligned) if aligned else None for k in METRICS}
    capital = sum(r["capital"] for r in aligned)/len(aligned) if aligned else None
    splits = [r["return_attribution"] for r in aligned]
    split = unavailable_attribution()
    if splits and all(s["status"] == "available" for s in splits):
        split = attribution_result([s["by_currency"] for s in splits], estimated=any(s["estimated"] for s in splits))
        for key in ('cash_dividends_cny','realized_interest_cny'):
            split[key]=math.fsum(s[key] for s in splits)
        split["additional_fx_cny"] = math.fsum(s["additional_fx_cny"] for s in splits)
    if split.get("status")=="available":
        split["residual_cny"]=summary["total_investment_return"] + split["additional_fx_cny"] - split["total_return_cny"]
    summary["return_attribution"] = split
    summary.update(months=len(aligned), rate_months=len(rates), salary_months=len(salaries),
                   salary_income=sum(salaries) if salaries else None,
                   cumulative_return=math.prod(1+x for x in rates)-1 if rates else None,
                   simple_return=summary["total_investment_return"]/capital if capital and capital > 0 else None)
    return summary


def panorama(store, params):
    with store.lock:
        state = store.overview()
        today = state["as_of"][:10]
        year = params.get("year", today[:4])
        first = _index(params.get("start", year+"-01"))
        end = _index(params.get("end", year+"-12"))
        if first < 12*1900 or end < first or end-first >= 120:
            raise ValueError("请选择有效起止月份，区间最长为十年")
        last = min(end, _index(today[:7]))
        rates = {k: state["settings"].get(k, v) for k, v in DEFAULTS.items()}
        live = _anchor(today, state["total"], state, "live")
        with store.db() as db:
            anchors, payroll, daily = _read(db, _month(first-1), _month(last), today, live)
            gaps = {d[:7] for d in pending_closes(db, today)}
            receipts = {r["ledger_id"]: dict(r) for r in db.execute(
                "SELECT ledger_id,currency,gross,tax,fees FROM dividend_receipts WHERE received_date BETWEEN ? AND ?",
                (_month(first)+"-01", today))}
            earliest = db.execute("""SELECT min(day) FROM (SELECT min(date) AS day FROM snapshots
                                   UNION ALL SELECT min(snapshot_date) FROM monthly_archives)""").fetchone()[0]
    ledger, audit = defaultdict(list), []
    for e in state["ledger"]:
        if _month(first) <= e["date"][:7] <= _month(last) and e["date"] <= today:
            ledger[e["date"][:7]].append(e)
            if e["kind"] == "adjustment":
                audit.append({k: e[k] for k in ("id", "date", "note", "base_flow")})
    rows = []
    for i in range(first, last+1):
        m = _month(i)
        start, close = anchors.get(_month(i-1)), anchors.get(m)
        current = m == today[:7] and (not close or close["source"] != "archive")
        salary = _salary(payroll.get(m, {}), ledger[m])
        rows.append(_row(m, start, close, salary, ledger[m], rates, current, m in gaps or _month(i-1) in gaps))
    return dict(start=_month(first), end=_month(end), as_of=today, earliest=earliest, rates=rates,
                months=rows, daily=daily, summary=_summary(rows), audit_details=audit,
                dividend_summary=dividend_summary((e for month in ledger.values() for e in month), state["accounts"], receipts))


def dividend_summary(entries, accounts, receipts):
    """Net ledger rows are authoritative. Join the original settlement once by ledger ID."""
    names = {a["id"]: a["name"] for a in accounts}
    grouped = {}
    for e in entries:
        if e["kind"] != "dividend":
            continue
        year, aid, currency = e["date"][:4], e.get("account_id"), e["currency"]
        key = year, aid, currency
        row = grouped.setdefault(key, dict(year=year, account_id=aid, account=names.get(aid, "未分账户"),
                                           currency=currency, count=0, gross=0, tax=0, fees=0, net=0, missing=0))
        row["count"] += 1
        row["net"] += e["amount"]
        receipt = receipts.get(e["id"], e)
        if (receipt.get("currency") != currency or not all(_number(receipt.get(k)) for k in ("gross", "tax", "fees"))
                or not math.isclose(receipt["gross"]-receipt["tax"]-receipt["fees"], e["amount"], abs_tol=.000001)):
            row["missing"] += 1
            continue
        for k in ("gross", "tax", "fees"):
            row[k] += receipt[k]
    for row in grouped.values():
        if row["missing"] == row["count"]:
            row.update(gross=None, tax=None, fees=None)
    return sorted(grouped.values(), key=lambda r: (r["year"], r["account"], r["currency"]))


def freeze_estimate(store, state, payroll, entries):
    """Project the same month pair as Panorama, with the live closing balance under review."""
    today = state["as_of"][:10]
    month = today[:7]
    prior = _month(_index(month)-1)
    with store.db() as db:
        anchors, _, _ = _read(db, prior, prior, today, None)
        pending = any(d[:7] in (prior, month) for d in pending_closes(db, today))
    close = _anchor(today, state["total"], state, "live")
    rates = {k: state["settings"].get(k, v) for k, v in DEFAULTS.items()}
    row = _row(month, anchors.get(prior), close, _salary(payroll, entries), entries, rates, False, pending)
    return {key: row[key] for key in ("status", "investable_delta", "total_investment_return", "net_savings", "implied_expense")}
