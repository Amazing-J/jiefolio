"""Frozen, invented data. No provider calls or reads from a persistent book."""

from datetime import date, timedelta

AS_OF = "2025-12-31"
ROWS = [
    ("cash", "Harbor cash", "cash", "CNY", 20000, 1, 1, "CN", "", "", "no"),
    ("term", "14-day term", "bond", "CNY", 30000, 1, 1, "CN", "", "", "no"),
    (
        "mainland",
        "Mainland index",
        "equity",
        "CNY",
        10000,
        2,
        1,
        "CN",
        "DEMO-CN",
        "",
        "no",
    ),
    (
        "harbor",
        "Orbit • Hong Kong",
        "equity",
        "HKD",
        1000,
        20,
        0.9,
        "HK",
        "DEMO-HK",
        "Orbit",
        "no",
    ),
    ("broad", "US broad fund", "equity", "USD", 100, 40, 7, "US", "DEMO-US", "", "no"),
    (
        "grant",
        "Orbit • employee grant",
        "equity",
        "USD",
        20,
        50,
        7,
        "US",
        "DEMO-G",
        "Orbit",
        "yes",
    ),
    (
        "restricted",
        "Restricted savings",
        "restricted",
        "CNY",
        12000,
        1,
        1,
        "CN",
        "",
        "",
        "no",
    ),
    ("debt", "Liability", "liability", "CNY", 5000, 1, 1, "CN", "", "", "no"),
]


def disclosure(symbol, currency, complete):
    weights = [
        ("Cloudberry", 0.2),
        ("Pine" if complete else "Fern", 0.8 if complete else 0.35),
    ]
    return dict(
        source="Synthetic disclosure",
        source_url="https://fund.example.invalid/facts",
        official=True,
        as_of=AS_OF,
        currency=currency,
        symbol=symbol,
        complete=complete,
        weight_basis="fund_net_assets",
        holdings=[
            dict(
                kind="stock",
                weight=w,
                issuer_id=name,
                issuer=name,
                currency=currency,
                symbol=name.upper(),
            )
            for name, w in weights
        ],
    )


ACTIVITY = [
    ("income", 7500, 7500, "cash", "合成工资"),
    ("expense", 1500, -1500, "cash", "日常消费"),
    ("dividend", 100, 0, "mainland", "模拟分红"),
    ("dividend", 150, 0, "term", "债券利息"),
    ("fee", 50, 0, "cash", "交易费用"),
    ("transfer", 400, 0, "cash", "内部划转"),
    ("buy", 1000, 0, "mainland", "模拟买入"),
    ("sell", 1000, 0, "mainland", "模拟卖出"),
    ("adjustment", 0, 0, "cash", "分类校正"),
]


def policy(day):
    return dict(
        initialized=True,
        cashflows_verified=True,
        auto_sync=False,
        exposure_targets_confirmed=True,
        targets_confirmed=True,
        targets=dict(
            cash=15,
            money_market=0,
            short_bond=0,
            bond=25,
            equity=60,
            wealth=0,
            multi_asset=0,
            other=0,
        ),
        exposure_targets=dict(cash=15, bond=25, other_index=45, stocks=15),
        red_line_policy=dict(
            debt_pct=8,
            leveraged_pct=0,
            employer_target_pct=10,
            employer_cap_pct=15,
            single_issuer_pct=12,
            direct_stocks_pct=24,
            china_pct=40,
            us_pct=45,
            cash_floor_pct=12,
            fx_min_pct=20,
            fx_max_pct=50,
            equity_drift_pp=5,
            bond_drift_pp=5,
            gold_drift_pp=4,
        ),
        wealth_policy=dict(confirmed=True, drift_band_pp=5),
        vesting_schedule=[
            dict(
                name="Orbit · 员工激励归属",
                date=(day + timedelta(days=21)).isoformat(),
                amount_cny=3500,
            )
        ],
        position_product_profiles={
            "term": dict(maturity_date=(day + timedelta(days=14)).isoformat())
        },
        cash_yield_percent=0,
        bank_wealth_yield_percent=0,
        bond_yield_percent=0,
    )


def history_point(live, mark, elapsed):
    from copy import deepcopy

    point = deepcopy(live)
    point["ledger"] = [r for r in live["ledger"] if r["date"] <= mark.isoformat()]
    point["fx"]["USD"]["rate"] = 6.9
    for p in point["positions"]:
        if p["id"] == "cash":
            p["quantity"] = 13800 - elapsed * 500
        if p["id"] == "mainland":
            p["price"] = 1.87
        if p["id"] == "restricted":
            p["quantity"] = 11500
        p["quote_date"] = mark.isoformat()
        p["native_value"] = p["quantity"] * p["price"]
        p["base_value"] = (
            p["native_value"]
            * point["fx"][p["currency"]]["rate"]
            * (-1 if p["id"] == "debt" else 1)
        )
    point["total"] = sum(p["base_value"] for p in point["positions"])
    point["allocation_total"] = sum(
        p["base_value"] for p in point["positions"] if p["include_allocation"]
    )
    for k in point["categories"]:
        point["categories"][k] = sum(
            p["base_value"] for p in point["positions"] if p["asset_class"] == k
        )
    return point


def build(app, path):
    """Create the example with the normal schema and valuation engine."""

    day = date.fromisoformat(app.today())
    store = app.Store(path, seed=False)
    store.demo_holdings = {
        symbol: dict(disclosure(symbol, cur, complete), as_of=day.isoformat())
        for symbol, cur, complete in [
            ("DEMO-CN", "CNY", True),
            ("DEMO-US", "USD", False),
        ]
    }
    close = day.replace(day=1) - timedelta(days=1)
    settings = policy(day)
    accounts = {}
    with store.db() as db:
        for c, rate in [("CNY", 1), ("USD", 7), ("HKD", 0.90)]:
            db.execute(
                "INSERT INTO fx VALUES(?,?,?,?,?)",
                (c, rate, app.today(), "合成演示", ""),
            )
        for (
            key,
            name,
            asset,
            currency,
            qty,
            price,
            _,
            region,
            symbol,
            issuer,
            employer,
        ) in ROWS:
            accounts[key] = aid = store.account(db, "模拟 · " + name, currency)
            if employer == "yes":
                settings["employer_grant_accounts"] = [aid]
            store.insert_position(
                db,
                dict(
                    id=key,
                    account_id=aid,
                    name=name,
                    asset_class=asset,
                    currency=currency,
                    quantity=qty,
                    price=price,
                    region=region,
                    symbol=symbol,
                    quote_symbol=symbol,
                    issuer=issuer,
                    strategy="direct"
                    if issuer
                    else "index"
                    if asset == "equity"
                    else "other",
                    provider="manual",
                    include_allocation=asset not in ("restricted", "liability"),
                    quote_source="合成演示",
                ),
            )
        for k, v in settings.items():
            store.put_setting(db, k, v)
        for i, (kind, amount, flow, key, note) in enumerate(ACTIVITY):
            db.execute(
                """INSERT INTO ledger(id,date,kind,account_id,position_id,quantity,price,amount,currency,base_flow,note,created_at,base_amount)
                       VALUES(?,?,?,?,?,?,?,?,'CNY',?,?,?,?)""",
                (
                    f"event{i}",
                    close.replace(day=i + 1).isoformat(),
                    kind,
                    accounts[key],
                    key,
                    500 if kind in ("buy", "sell") else None,
                    2 if kind in ("buy", "sell") else None,
                    amount,
                    flow,
                    note,
                    app.now(),
                    amount,
                ),
            )
    live = store.overview()
    import json

    with store.db() as db:
        baseline = {
            k: live[k]
            for k in (
                "accounts",
                "positions",
                "ledger",
                "total",
                "exposure_allocation",
                "fx",
            )
        }
        payload = dict(
            saves=[
                dict(id="demo-close", snapshot_date=close.isoformat(), state=baseline)
            ]
        )
        db.execute(
            "INSERT INTO collection_drafts VALUES(?,?,?)",
            (close.strftime("%Y-%m"), json.dumps(payload), app.now()),
        )
    months = []
    cursor = close.replace(day=1)
    for i in range(13):
        cursor = cursor - timedelta(days=1)
        months.insert(0, cursor)
        cursor = cursor.replace(day=1)
    with store.db() as db:
        store.put_setting(db, "baseline_date", months[0].isoformat())
        for mark in [
            *months,
            close,
            *[
                day - timedelta(days=i)
                for i in range(29, 0, -1)
                if day - timedelta(days=i) > close
            ],
            day,
        ]:
            if mark >= close:
                store.save_snapshot(db, live, mark.isoformat())
                continue
            elapsed = 12 - months.index(mark)
            point = history_point(live, mark, elapsed)
            point["whole_wealth_exposure"] = app.aggregate_exposure(
                point["positions"], settings, mark.isoformat()
            )
            store.save_snapshot(db, point, mark.isoformat())
    return store
