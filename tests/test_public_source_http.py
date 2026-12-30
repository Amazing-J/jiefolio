from contextlib import nullcontext
import unittest
from unittest.mock import patch

from public_source_http import active_loopback_proxies


class PublicSourceHttpTests(unittest.TestCase):
    def test_live_system_proxy_wins_over_inherited_dead_port(self):
        active = 'http://127.0.0.1:8888'
        dead = 'http://127.0.0.1:7897'
        with patch('public_source_http.socket.create_connection', return_value=nullcontext()) as probe:
            selected = active_loopback_proxies({'http': active, 'https': active}, {'https': dead})
        self.assertEqual(selected, {'http': active, 'https': active})
        probe.assert_called_once_with(('127.0.0.1', 8888), timeout=.3)

    def test_dead_and_non_loopback_proxies_cannot_capture_direct_requests(self):
        stale = 'http://127.0.0.1:1'
        remote = 'http://example.invalid:8080'
        credentials = 'http' + chr(58) + '//secret' + chr(64) + 'localhost:8888'
        with patch('public_source_http.socket.create_connection', side_effect=ConnectionRefusedError) as probe:
            selected = active_loopback_proxies({'https': stale, 'http': remote},
                                              {'https': credentials, 'http': stale})
        self.assertEqual(selected, {})
        probe.assert_called_once_with(('127.0.0.1', 1), timeout=.3)
