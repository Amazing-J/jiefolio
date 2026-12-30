"""Explicit opt-ins and authenticated synthetic HTTP fixtures."""

import secrets
import app

PASSWORD = secrets.token_urlsafe(25)


def open_registration(auth):
    with auth.db() as db:
        db.execute(
            "INSERT OR REPLACE INTO auth_meta VALUES('registration_enabled','true')"
        )


class ScheduledStore(app.Store):
    def __init__(self, path, *args, **kwargs):
        existed = path.exists()
        super().__init__(path, *args, **kwargs)
        if not existed:
            with self.db() as db:
                self.put_setting(db, "auto_sync", True)


class SignedIn:
    """Test-only stand-in for the authenticated single-user transport."""

    def user(self, token, origin):
        return "synthetic"


def headers(server):
    return {
        "Origin": "http://127.0.0.1:" + str(server.server_port),
        "Content-Type": "application/json",
        "X-JieFolio-App": "1",
    }
