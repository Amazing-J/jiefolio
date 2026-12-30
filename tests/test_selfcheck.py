import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import selfcheck


class SelfCheckTests(unittest.TestCase):
    def test_default_and_explicit_offline(self):
        for args in ([], ["--offline"]):
            proc = subprocess.run([sys.executable, "-IB", Path(selfcheck.__file__), *args],
                                  capture_output=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["mode"], "offline")
            self.assertTrue(report["ok"])
            self.assertEqual(report["health"], "ok")
            self.assertGreaterEqual(report["sync"], 2)
            self.assertEqual(report["errors"], 0)
            self.assertAlmostEqual(report["net_worth"], 1280)

    def test_live_requires_consent_before_probe(self):
        with patch.dict(selfcheck.os.environ,{},clear=True),patch.object(selfcheck,'health') as health:
            with self.assertRaises(selfcheck.Failed):selfcheck.live()
            health.assert_not_called()

    @patch.dict(selfcheck.os.environ,JIEFOLIO_NETWORK='on',JIEFOLIO_ADAPTERS='market')
    def test_live_is_loopback_and_does_not_request_ledger(self):
        with patch.object(selfcheck.http.client, "HTTPConnection") as http, \
                patch.object(selfcheck.subprocess, "run") as run:
            response = Mock(status=200)
            http.return_value.getresponse.side_effect = [response, Mock(status=403)]
            response.read.return_value = b'{"ok":true,"db_ok":true}'
            run.return_value = subprocess.CompletedProcess([], 0, b'{"ok":true}')
            self.assertEqual(selfcheck.live()["deep"], "access_denied")
            self.assertEqual(http.call_args.args, ("127.0.0.1", 8765))
            self.assertEqual(http.return_value.request.call_args.args, ("GET", "/api/health/deep"))
            self.assertEqual(run.call_args.args[0][-1], "--json")
            self.assertNotIn("--db", run.call_args.args[0])

    @patch.dict(selfcheck.os.environ,JIEFOLIO_NETWORK="on",JIEFOLIO_ADAPTERS="market")
    def test_live_fails_when_source_check_fails(self):
        with patch.object(selfcheck, "health", return_value="ok"), \
                patch.object(selfcheck.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)), \
                self.assertRaises(selfcheck.Failed):
            selfcheck.live()
