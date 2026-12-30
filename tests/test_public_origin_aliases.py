import unittest
from unittest.mock import patch
from types import SimpleNamespace
import runtime_policy as runtime
from remote_access import authorize, validate_public_origin

ORIGIN = "https://ledger.example.invalid"


class OriginTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(runtime, "_enabled", runtime.LOCAL))
        self.args = SimpleNamespace(port=8765, create_admin=False, demo=False)

    def test_no_implicit_alias_or_forwarded_authority(self):
        for peer in ("127.0.0.1", "192.0.2.1"):
            for host in (
                "ledger.example.invalid",
                "ledger.example.invalid:443",
                "192.0.2.44",
                "localhost:8765",
            ):
                headers = {"Host": host, "Origin": ORIGIN}
                result = authorize(
                    headers, transport="proxy", peer=peer, public_origin=ORIGIN
                )[0]
                self.assertEqual(
                    result, peer == "127.0.0.1" and host == "ledger.example.invalid"
                )

    def test_explicit_https_required(self):
        for origin in (
            "",
            "http://ledger.example.invalid",
            ORIGIN + "/",
            ORIGIN + "?foo",
            ORIGIN + "#f",
        ):
            with self.assertRaises(ValueError):
                runtime.configure(
                    self.args, dict(JIEFOLIO_TRANSPORT="proxy", JIEFOLIO_ORIGIN=origin)
                )

    def test_defaults_and_network_consent(self):
        self.assertEqual(
            runtime.configure(self.args, {}), ("local", None, False, "closed")
        )
        for network in ("on", "off"):
            env = dict(JIEFOLIO_NETWORK=network, JIEFOLIO_ADAPTERS="csv,market")
            runtime.configure(self.args, env)
            self.assertEqual("market" in runtime.adapters(), network == "on")
            runtime.configure(self.args, dict(env, JIEFOLIO_DEMO="1"))
            self.assertEqual(runtime.adapters(), runtime.LOCAL)
