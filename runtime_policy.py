"""Explicit offline-first process configuration. One listener, one private data root."""

import argparse
import contextlib
import getpass
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import sys
import tempfile
import threading
from storage import private_dir
import remote_access

_service = False


def service_allows(provider):
    """Only installed services can reach these adapters through HTTP or a scheduler."""
    provider = {"ths": "ths_ledger", "tos": "snaptrade"}.get(provider, provider)
    return not _service or provider in _enabled


LOCAL = frozenset(("manual", "csv"))
EXTERNAL = frozenset(
    ("market", "futu", "schwab", "snaptrade", "ths_ledger", "ths", "hithink", "tushare")
)
_enabled = LOCAL


def adapters():
    return _enabled


def read_object(stream, size):
    def unique(fields):
        if len(dict(fields)) != len(fields):
            raise ValueError("重复字段")
        return dict(fields)

    def number(text):
        n = float(text)
        if not math.isfinite(n):
            raise ValueError("无效数字")
        return n

    raw = stream.read(size)
    if len(raw) != size or not raw:
        raise ValueError("请求不完整")
    return json.loads(
        raw.decode(),
        object_pairs_hook=unique,
        parse_constant=number,
        parse_float=number,
    )


def connection_allowed(path, data):
    action = path.split("/")[3]
    if action in ("apply", "preview", "unlink"):
        return True
    if action == "import":
        return "csv" in _enabled
    if action == "sources":
        return "market" in _enabled
    provider = data.get("provider") if action in ("save", "test", "fetch") else action
    return provider in _enabled & EXTERNAL


def permitted(path, demo):
    if demo and path in (
        "/api/collection/upload",
        "/api/import/commit",
        "/api/import/preview",
    ):
        return False
    if path.startswith("/api/connections/"):
        if demo:
            return False
        if "/snaptrade/" in path:
            return "snaptrade" in _enabled
    if path.startswith("/api/import/"):
        return "csv" in _enabled
    if (
        path.endswith("/refresh")
        or path == "/api/sync"
        or path.startswith("/api/instruments/")
    ):
        return "market" in _enabled
    return True


def offline(event, args):
    if event in (
        "socket.connect",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
        "socket.getnameinfo",
        "socket.sendto",
        "socket.sendmsg",
        "os.system",
        "subprocess.Popen",
    ):
        raise PermissionError("Network disabled")


def configure(args, env):
    global _enabled
    transport = env.get("JIEFOLIO_TRANSPORT", "local")
    if (
        transport not in ("local", "container", "proxy")
        or not 1024 <= args.port <= 65535
    ):
        raise ValueError("Invalid transport or port")
    origin = (
        remote_access.validate_public_origin(env.get("JIEFOLIO_ORIGIN"))
        if transport == "proxy"
        else None
    )
    if transport == "proxy" and not origin:
        raise ValueError("An explicit HTTPS origin is required")
    flag = env.get("JIEFOLIO_DEMO", "0")
    registration = env.get("JIEFOLIO_REGISTRATION", "closed")
    network = env.get("JIEFOLIO_NETWORK", "off")
    if (
        flag not in ("0", "1")
        or registration not in ("closed", "open")
        or network not in ("off", "on")
    ):
        raise ValueError("Invalid runtime flag")
    demo = args.demo or flag == "1"
    if demo and (origin or args.create_admin):
        raise ValueError("Demo cannot provision accounts or use a public origin")
    enabled = frozenset(env.get("JIEFOLIO_ADAPTERS", "manual,csv").split(","))
    if "ths" in enabled:
        enabled = enabled | {"ths_ledger"}
    if enabled - (LOCAL | EXTERNAL):
        raise ValueError("Unknown adapter")
    _enabled = LOCAL if demo else enabled if network == "on" else enabled & LOCAL
    return transport, origin, demo, registration


def run(app):
    global _service
    _service = True
    os.umask(0o077)
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--create-admin", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-sync", action="store_true")
    args = parser.parse_args()
    try:
        transport, origin, synthetic, registration = configure(args, os.environ)
        if "hithink" not in _enabled:
            os.environ.pop("HITHINK_FINANCE_API_KEY", None)
        if "market" not in _enabled:
            os.environ.pop("JIEFOLIO_FUND_HOLDINGS_ROOT", None)
        if not _enabled & EXTERNAL:
            sys.addaudithook(offline)
        with contextlib.ExitStack() as stack:
            if synthetic:
                root = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="jiefolio-demo-")
                    )
                ).resolve()
                app.personal_auth.COOKIE_LOCAL = "jiefolio_demo"
            else:
                root = private_dir(
                    os.environ.get("JIEFOLIO_DATA_DIR", Path.home() / ".jiefolio")
                )
            os.environ["JIEFOLIO_CACHE_DIR"] = str(private_dir(root / "cache"))
            auth = app.multiuser_auth.MultiUserAuth(root / "auth.sqlite3")
            if args.create_admin:
                if not sys.stdin.isatty():
                    raise ValueError("Interactive terminal required")
                name = input("Administrator username: ")
                phrase = getpass.getpass("Password (12–128 characters): ")
                if phrase != getpass.getpass("Confirm password: "):
                    raise ValueError("Passwords differ")
                auth.provision_primary(name, phrase)
                if registration == "open":
                    with auth.db() as db:
                        db.execute(
                            "INSERT INTO auth_meta VALUES('registration_enabled','true')"
                        )
                print("Administrator created")
                return
            if synthetic:
                import demo

                secret = secrets.token_urlsafe(32)
                auth.provision_primary("demo", secret)
                store = demo.build(app, root / "assets.sqlite3")
            else:
                store = app.Store(root / "assets.sqlite3")

            class Listener(app.ThreadingHTTPServer):
                daemon_threads = False

                def server_bind(self):
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                    self.socket.bind(self.server_address)
                    self.server_address = self.socket.getsockname()
                    self.server_name, self.server_port = self.server_address

                def get_request(self):
                    sock, addr = super().get_request()
                    sock.settimeout(10)
                    return sock, addr

            bind = "0.0.0.0" if transport == "container" else "127.0.0.1"
            server = stack.enter_context(Listener((bind, args.port), app.Handler))
            server.store, server.auth, server.transport = store, auth, transport
            server.public_origin, server.demo = origin, synthetic
            if synthetic:
                server.demo_secret = secret
            stop = threading.Event()

            def schedule(tenant):
                if "market" in _enabled and not args.no_sync:
                    threading.Thread(
                        target=app.background, args=(tenant, stop), daemon=True
                    ).start()

            server.tenants = app.multiuser_auth.TenantRegistry(auth, store, schedule)
            store.background_allowed = lambda: server.tenants.is_active(store)
            schedule(store)
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            print(
                ("Synthetic demo" if synthetic else "JieFolio")
                + " · "
                + (origin or f"http://127.0.0.1:{args.port}"),
                flush=True,
            )
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
    except (ValueError, app.personal_auth.AuthError) as exc:
        parser.error(str(exc))
