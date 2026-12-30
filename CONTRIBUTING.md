# Contributing

Use a clean checkout, Python 3.12 and Node 20. All tests use synthetic data. Keep network access disabled. Do not commit local settings, real financial data, cookies, private keys, vendor artwork or captured documents. Provide independent licensing evidence for new assets.

Run the gate before publishing any commit. Review new paths explicitly. The staged gate inspects the Git index. The history gate walks every commit reachable from the selected revision.

```sh
python3 -I -B scripts/check_oss_hygiene.py --staged
python3 -I -B scripts/check_oss_hygiene.py HEAD
git ls-files -z '*.py' | xargs -0 python3 -m py_compile
for script in static/*.js; do node --check "$script" || exit 1; done
python3 -B selfcheck.py --offline
python3 -B scripts/offline_tests.py
python3 -m pip install playwright
python3 -m playwright install chromium
python3 -B scripts/browser_smoke.py
docker compose config --quiet
docker build -t jiefolio:local .
```

For storage, authentication and calculation changes, add failure-path tests. Verify first-run behavior, tenant isolation, stale-session rejection, partial valuation and read-only simulation. Keep debug output free of financial records. Update the container context allowlist and explicit copy instructions together for runtime changes.

Contributions are distributed under the Apache License 2.0. New external integrations must be opt-in and disclose data sent, permission requirements, error handling and source terms. Use only synthetic fixtures for review.
