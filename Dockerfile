FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    JIEFOLIO_DATA_DIR=/var/lib/jiefolio JIEFOLIO_TRANSPORT=container \
    JIEFOLIO_NETWORK=off JIEFOLIO_ADAPTERS=manual,csv JIEFOLIO_REGISTRATION=closed
WORKDIR /opt/jiefolio
RUN groupadd --gid 10001 jiefolio && useradd --uid 10001 --gid 10001 --no-create-home jiefolio \
 && install -d -m 0700 -o 10001 -g 10001 /var/lib/jiefolio
COPY requirements-core.txt ./
RUN python -m pip install --disable-pip-version-check --no-cache-dir -r requirements-core.txt
COPY a_share_research.py allocation_recommendation.py allocation_views.py annual_review.py app.py benchmark_data.py benchmark_review.py bond_fund_data.py bond_fund_scoring.py bond_market.py check_free_sources.py cninfo_research.py collection_workflow.py connectors.py demo.py desktop_observations.py dividend_discovery.py dividend_public_cache.py dividend_stock_data.py dividend_stock_scoring.py earnings_changes.py exposure.py free_market_sources.py fund_discovery.py fund_holdings_cache.py fund_risk.py fund_updates.py instrument_resolver.py jiefolio_mcp.py market_calendar.py market_radar.py market_sources.py multiuser_auth.py native_stock_research.py notification_center.py official_fund_holdings.py personal_auth.py portfolio_correlations.py portfolio_diversification.py portfolio_tools.py privacy_projection.py product_identity.py professional_targets.py provident_interest.py public_source_http.py refresh_policy.py remote_access.py research_source_status.py runtime_policy.py schwab_integration.py schwab_sync_policy.py selfcheck.py snaptrade_portfolio.py snaptrade_readonly.py stock_analysis.py stock_financial_review.py stock_research_data.py storage.py tencent_market.py thesis_reviews.py wealth_advice.py wealth_reports.py wealth_steward.py ./
COPY static/account.js static/allocation-lenses.js static/allocation-recommendation.js static/app-icon.png static/app-icon.svg static/app.js static/benchmark-review.css static/benchmark-review.js static/collection.js static/connections.js static/dividend-discovery.css static/dividend-discovery.js static/fund-discovery.css static/fund-discovery.js static/glance.js static/index.html static/live-view.js static/login.css static/login.html static/login.js static/manifest.webmanifest static/market-radar.js static/monthly.js static/panorama.css static/panorama.js static/platform-template.csv static/products.js static/projection.js static/research-upgrades.css static/research-upgrades.js static/reviews.js static/snaptrade-oauth-callback.html static/snaptrade-oauth-callback.js static/steward.js static/stock-analysis.css static/stock-analysis.js static/style.css static/template.csv static/ths-oauth-callback.html static/ths-oauth-callback.js ./static/
COPY static/logos/generic-bank.svg static/logos/generic-cash.svg static/logos/generic-fund.svg static/logos/generic-liability.svg static/logos/generic-restricted.svg static/logos/generic-stock.svg ./static/logos/
USER 10001:10001
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
 CMD ["python","-B","-c","import http.client,json; c=http.client.HTTPConnection('127.0.0.1',8765,timeout=3); c.request('GET','/api/health'); r=c.getresponse(); raise SystemExit(0 if r.status==200 and json.load(r).get('db_ok') is True else 1)"]
ENTRYPOINT ["python","-B","app.py"]
