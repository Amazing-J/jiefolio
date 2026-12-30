"""Private local storage. No discovery, import or schema migration on a read."""

from contextlib import closing
import sys
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading


def private_dir(path):
    root = Path(path).absolute()
    # On macOS, the system temp and variable directories are root-owned aliases.
    if sys.platform == "darwin" and root.parts[1:2] in (("var",), ("tmp",)):
        root = Path("/private") / root.relative_to("/")
    if root == Path(root.anchor) or ".." in root.parts:
        raise ValueError("Choose a dedicated data directory")
    for item in (*reversed(root.parents), root):
        try:
            mode = item.lstat()
        except FileNotFoundError:
            item.mkdir(mode=0o700)
            mode = item.lstat()
        if not stat.S_ISDIR(mode.st_mode) or mode.st_uid not in (0, os.getuid()):
            raise ValueError("Untrusted directory")
        if mode.st_mode & 0o022 and not mode.st_mode & stat.S_ISVTX:
            raise ValueError("Writable by another user")
    if mode.st_uid != os.getuid() or mode.st_mode & 0o077:
        raise ValueError("Use an owner-only data directory (0700)")
    return root


def private_file(path, *, create=True):
    path = Path(path).absolute()
    root = private_dir(path.parent)
    for suffix in ("", "-journal", "-wal", "-shm"):
        item = root / (path.name + suffix)
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
        ):
            raise ValueError("Unsafe database file")
        if info.st_mode & 0o077:
            raise ValueError("Private database permissions required (0600)")
    if not create:
        return path
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(fd)
    return path


def cache_path(name):
    # Runtime initializes a private root before opening any account.
    # Bare library callers must supply an explicit cache to use persistent data.
    root = os.environ.get("JIEFOLIO_CACHE_DIR")
    if not root:
        return Path(os.devnull) / name
    return Path(root) / name
