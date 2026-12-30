from tests import support
"""Exercise the HTTP handler's real header/body writes with a synthetic socket."""
import io
import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import app


GET = b"GET /api/state HTTP/1.1\r\nHost: 127.0.0.1:8765\r\nOrigin: http://127.0.0.1:8765\r\n\r\n"
POST = (b"POST /api/positions HTTP/1.1\r\nHost: 127.0.0.1:8765\r\nOrigin: http://127.0.0.1:8765\r\nX-JieFolio-App: 1\r\n"
        b"Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")


class ResponseDisconnectTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock()
        self.store.overview.return_value = {"total": 12}
        self.store.create_position.return_value = "synthetic"

    def exchange(self, request=GET, fail_at=None, error=None):
        self.statuses, self.writes = [], []
        statuses = self.statuses

        class Handler(app.Handler):
            protocol_version = "HTTP/1.1"  # Detect reuse of a broken connection.

            def log_request(self, code, size="-"):
                statuses.append(code)

        def sendall(data):
            self.writes.append(data)
            if len(self.writes) == fail_at:
                raise error

        sock = Mock(sendall=sendall)
        sock.makefile.return_value = io.BytesIO(request)
        server = SimpleNamespace(store=self.store, auth=support.SignedIn(),server_port=8765)
        handler = Handler(sock, ("127.0.0.1", 1), server)
        self.assertTrue(handler.rfile.closed and handler.wfile.closed)

    def test_normal_reply_keeps_headers_and_body(self):
        self.exchange()
        self.assertEqual(self.statuses, [200])
        header, body = self.writes
        self.assertIn(b"HTTP/1.1 200 OK", header)
        self.assertIn(f"Content-Length: {len(body)}\r\n".encode(), header)
        self.assertEqual(json.loads(body), {"total": 12, "viewer_id": None,"adapters": sorted(app.runtime.adapters()),"demo":False})

    def test_disconnect_stops_writes_and_drops_queued_request(self):
        for failure in (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            for phase in (1, 2):
                with self.subTest(failure=failure, phase=phase):
                    self.exchange(GET + GET, phase, failure())
                    self.assertEqual(self.statuses, [200])
                    self.assertEqual(len(self.writes), phase)

    def test_disconnect_after_commit_never_replays_post_or_replies_twice(self):
        self.exchange(POST + POST, 2, BrokenPipeError())
        self.store.create_position.assert_called_once_with({})
        self.store.capture.assert_called_once_with()
        self.assertEqual(self.statuses, [200])
        self.assertEqual(len(self.writes), 2)
        self.assertTrue(json.loads(self.writes[1])["committed"])

    def test_upstream_and_database_errors_still_return_one_redacted_500(self):
        for failure in (ConnectionResetError, BrokenPipeError, sqlite3.OperationalError, RuntimeError):
            with self.subTest(failure=failure):
                self.store.overview.side_effect = failure("synthetic-private-detail")
                self.exchange()
                self.assertEqual(self.statuses, [500])
                header, body = self.writes
                self.assertIn(b"HTTP/1.1 500", header)
                self.assertIn("error", json.loads(body))
                self.assertNotIn(b"synthetic-private-detail", body)

    def test_failed_post_is_still_logged_if_client_cancels_the_error_response(self):
        self.store.create_position.side_effect = ConnectionResetError("synthetic upstream")
        self.exchange(POST, 2, BrokenPipeError())
        self.assertEqual(self.statuses, [500])
        self.store.create_position.assert_called_once_with({})
        self.store.capture.assert_not_called()
        self.assertIn("error", json.loads(self.writes[1]))

    def test_unrelated_write_error_is_not_silenced(self):
        self.store.overview.side_effect = RuntimeError("synthetic")
        with self.assertRaisesRegex(OSError, "local failure"):
            self.exchange(GET, 2, OSError("local failure"))
        self.assertEqual(self.statuses, [500])
