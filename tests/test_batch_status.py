"""Only synthetic stores, no devices or remote workers."""

import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
import app


class BatchStatusTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "synthetic.db"
        self.store = app.Store(self.path)
        self.at = app.datetime(2026, 11, 6, 9, 5, tzinfo=app.TZ)
        self.fetch = self.enterContext(patch("app.sync_quotes", return_value=[]))

    def test_disabled_and_empty_by_default(self):
        self.assertFalse(app.daily_update(self.store, self.at))
        self.fetch.assert_not_called()
        state = self.store.overview()
        self.assertEqual(state["positions"], [])
        self.assertEqual(set(state["fx"]), {"CNY"})
        self.assertFalse(state["steward"]["targets_confirmed"])
        self.assertFalse(state["steward"]["red_lines"]["summary"]["total"])

    def test_unique_claim_survives_restart(self):
        self.store.settings(dict(auto_sync=True))
        app.daily_update(self.store, self.at)
        self.fetch.assert_called_once()
        self.assertFalse(app.daily_update(app.Store(self.path), self.at))
        self.fetch.assert_called_once()

    def test_scheduling_consent_is_per_tenant(self):
        self.store.settings(dict(auto_sync=True))
        self.assertFalse(
            app.daily_update(app.Store(self.path.with_name("second.db")), self.at)
        )
        self.fetch.assert_not_called()
