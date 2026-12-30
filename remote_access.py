"""Exact browser authorities and transport-specific peer checks."""

import re
import urllib.parse


def validate_public_origin(value):
    if not value:
        return None
    u = urllib.parse.urlsplit(value)
    try:
        port = u.port
    except ValueError:
        raise ValueError("公网入口端口无效") from None
    if (
        u.scheme != "https"
        or not u.hostname
        or u.username
        or u.password
        or u.path
        or u.query
        or u.fragment
        or not re.fullmatch(r"[a-z0-9.-]+", u.hostname)
        or u.hostname.endswith(".")
        or u.netloc != u.hostname + (":" + str(port) if port else "")
    ):
        raise ValueError("公网入口必须是准确的HTTPS地址（不带路径）")
    return value


def public_origin_for_host(host, public_origin=None, public_origin_aliases=()):
    """Match a configured HTTPS origin by its exact authority."""
    if not public_origin:
        return None
    for origin in (public_origin, *public_origin_aliases):
        if host == urllib.parse.urlsplit(origin).netloc:
            return origin
    return None


def authorize(
    headers,
    config=None,
    write=False,
    peer="127.0.0.1",
    public_origin=None,
    public_origin_aliases=(),
    *,
    transport="local",
    port=8765,
):
    denied = (False, "请求来源不受信任")
    if transport not in ("local", "container", "proxy") or (
        transport != "container" and peer not in ("127.0.0.1", "::1")
    ):
        return denied
    if any(
        k.lower().startswith(
            (
                "forwarded",
                "x-forwarded",
                "x-real-ip",
                "tailscale-",
                "x-heng-",
                "x-original-",
            )
        )
        for k in headers
    ):
        return denied
    if any(k in headers for k in ("Transfer-Encoding", "Content-Encoding")):
        return denied
    for key in (
        "Host",
        "Origin",
        "Content-Type",
        "Content-Length",
        "Cookie",
        "X-JieFolio-App",
        "X-JieFolio-Viewer",
    ):
        if hasattr(headers, "get_all") and len(headers.get_all(key, [])) > 1:
            return denied
    host = headers.get("Host")
    if public_origin or transport == "proxy":
        if (
            not public_origin
            or public_origin_for_host(host, public_origin) != public_origin
        ):
            return denied
        expected = public_origin
    else:
        if host != f"127.0.0.1:{port}":
            return denied
        expected = "http://" + host
    if headers.get("Origin") not in (None, expected) or headers.get(
        "Sec-Fetch-Site"
    ) not in (None, "none", "same-origin"):
        return denied
    if write and (
        headers.get("Origin") != expected or headers.get("X-JieFolio-App") != "1"
    ):
        return denied
    if write and (
        headers.get("Content-Type", "").split(";")[0].strip().lower()
        != "application/json"
        or not re.fullmatch("[0-9]{1,7}", headers.get("Content-Length", ""))
    ):
        return False, "请提交有效 JSON"
    return True, ""
