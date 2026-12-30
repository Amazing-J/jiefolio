"""Render an allowlisted, read-only projection without serializing the ledger."""

import math


def render(state, mode, demo=False):
    if mode not in ("masked", "unit100"):
        raise ValueError("隐私模式无效")
    base = state["total"]
    usable = (
        state.get("valuation_complete") is not False
        and base is not None
        and base > 0
        and math.isfinite(base)
    )
    limited = mode == "unit100" and not usable
    if limited:
        mode = "masked"

    def units(amount):
        if mode == "masked" or amount is None or not math.isfinite(amount):
            return "••••"
        return f"{100 * amount / base:,.2f} 份"

    def card(label, value):
        return f"<div><small>{label}</small><strong>{units(value)}</strong></div>"

    totals = (
        card("净资产", base)
        + card("可配置资产", state["exposure_allocation"]["total"])
        + card("负债", state["steward"]["liabilities"])
    )
    positions = "".join(
        card(f"持仓 {i:02}", p.get("base_value"))
        for i, p in enumerate(state["positions"], 1)
    )
    series = "".join(
        card(f"节点 {i:02}", row.get("total"))
        for i, row in enumerate(state["snapshots"][-12:], 1)
    )
    title = "100 份归一化" if mode == "unit100" else "隐私打码"
    notice = "净资产须为正数且估值完整，暂停归一化。" if limited else ""
    action = "返回工作台" if limited or mode == "unit100" else "切换到 100 份"
    banner = '<aside id="demo-banner">合成演示 · Synthetic demo</aside>' if demo else ""
    return f"""<!doctype html><html lang="zh-CN" data-privacy="{mode}">
    <head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>JieFolio · 隐私视图</title><link rel="stylesheet" href="/style.css">
    <script defer src="/projection.js"></script></head><body>{banner}
    <main class="projection" id="page-overview"><header><b>JieFolio · {title}</b>
    <button id="privacy-toggle" class="button primary" data-exit="{int(limited or mode == "unit100")}">{action}</button>
    </header><p>{notice}只读视图 · 当前净资产折合 100 份。持仓比例仍可能暴露身份，请仅分享合成演示。</p>
    <h2>总览</h2><section>{totals}</section><h2>匿名持仓</h2><section>{positions}</section>
    <h2>近期净资产</h2><section>{series}</section></main></body></html>""".encode()
