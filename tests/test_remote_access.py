from email.message import Message
from unittest import TestCase
from remote_access import authorize


class AccessPolicyTests(TestCase):
    def request(self, **headers):
        h = Message()
        for k, v in {
            "Host": "127.0.0.1:8765",
            "Origin": "http://127.0.0.1:8765",
            "Content-Type": "application/json",
            "Content-Length": "2",
            "X-JieFolio-App": "1",
            **headers,
        }.items():
            if v is not None:
                h[k] = v
        return h

    def test_write_requires_exact_headers(self):
        for mode in ("local", "container"):
            self.assertTrue(authorize(self.request(), transport=mode, write=True)[0])
            for key in self.request():
                for val in (None, "wrong"):
                    self.assertFalse(
                        authorize(
                            self.request(**{key: val}), transport=mode, write=True
                        )[0],
                        key,
                    )
                h = self.request()
                h[key] = h[key]
                self.assertFalse(authorize(h, transport=mode, write=True)[0])

    def test_network_peer_needs_explicit_container_transport(self):
        for mode in ("local", "container", "proxy", "unknown"):
            self.assertEqual(
                authorize(self.request(), transport=mode, peer="192.0.2.2")[0],
                mode == "container",
            )

    def test_forwarding_and_transfer_headers_are_rejected(self):
        for header in (
            "Forwarded",
            "X-Forwarded-For",
            "X-Real-IP",
            "Transfer-Encoding",
            "Content-Encoding",
        ):
            self.assertFalse(authorize(self.request(**{header: "fake"}))[0])
