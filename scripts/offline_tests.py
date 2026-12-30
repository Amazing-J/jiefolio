"""Discover every synthetic unittest. Permit only loopback test clients."""

import ipaddress
from concurrent.futures import ThreadPoolExecutor
import re
import subprocess
import tempfile
import os
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


def guard(event, args):
    if event in ("socket.getaddrinfo", "socket.connect", "socket.sendto"):
        address = args[0] if event == "socket.getaddrinfo" else args[1][0]
        try:
            if ipaddress.ip_address(address).is_loopback:
                return
        except ValueError:
            pass
        raise PermissionError("Offline tests cannot contact external services")
    if event in ("socket.gethostbyname", "socket.gethostbyaddr", "socket.sendmsg"):
        raise PermissionError("External lookups disabled")


def run_module(path):
    # A fresh interpreter per module keeps clocks, provider stubs, caches and
    # account state local to the test that installed them.
    with tempfile.TemporaryDirectory() as root:
        env = dict(PATH=os.environ["PATH"], TMPDIR=root, HOME=root)
        result = subprocess.run(
            [sys.executable, "-IB", str(Path(__file__).resolve()), path.stem],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
        )
        count = re.search(r"^Ran (\d+) tests? in ", result.stderr, re.MULTILINE)
        if result.returncode or not count:
            print(path.name, result.stderr, file=sys.stderr)
            return None
        return int(count[1])


if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) == 2:
        sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
        sys.addaudithook(guard)
        suite = unittest.defaultTestLoader.loadTestsFromName(sys.argv[1])
        result = unittest.TextTestRunner().run(suite)
        sys.exit(
            0
            if result.testsRun and result.wasSuccessful() and not result.skipped
            else 1
        )
    modules = sorted((ROOT / "tests").rglob("test_*.py"))
    if not modules or len(sys.argv) != 1:
        sys.exit("Expected a nonempty suite and no command line arguments")
    with ThreadPoolExecutor(max_workers=4) as pool:
        counts = list(pool.map(run_module, modules))
    if None in counts:
        sys.exit(f"Failed modules: {counts.count(None)}")
    print(f"OK · {sum(counts)} tests in {len(modules)} modules · 0 skipped")
