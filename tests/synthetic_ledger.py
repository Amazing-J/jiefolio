"""Small fictitious ledger. Exercise Store.seed without reading the checkout's data."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import app


def synthetic_store(path: Path, opening_date: str) -> app.Store:
    snapshot = {
        "date": opening_date,
        "fx": {"CNY": 1, "USD": 7, "HKD": .85},
        "accounts": [
            ["合成甲", "CNY", 1000.25, "wealth", "other"],
            ["合成乙", "CNY", 2400, "wealth", "other"],
            ["合成丙", "CNY", 550, "wealth", "other"],
            ["合成丁", "CNY", 10000, "wealth", "other"],
            ["合成受限", "CNY", 600.50, "restricted", "other"],
        ],
        "stocks": [
            dict(account="合成授予", name="合成甲股", symbol="SYNX", currency="USD",
                 quantity=2, value=140.21, value_currency="HKD"),
            dict(account="合成自购", name="合成乙股", symbol="SYNY", currency="USD",
                 quantity=3, value=30.25, value_currency="USD"),
        ],
    }
    return app.Store(path,fixture=snapshot)
