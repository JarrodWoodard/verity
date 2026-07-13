"""Verity netlock — Python-level network egress filter.

Monkeypatches urllib.request, urllib.request.urlopen, httpx, requests,
aiohttp.ClientSession, and websockets.connect so that any outbound call
whose destination host is not in the allowlist raises a NetworkLockError
instead of going out.

This is Layer 2 of the three-layer privacy guarantee:
  1. Source patches (verity/patches/) strip the call sites.
  2. Python netlock (this file) catches anything the patches missed.
  3. OS network namespace (scripts/airgap.sh) catches anything that
     bypasses Python entirely (e.g. subprocess-spawned tools).

Activate by importing this module BEFORE importing Hermes:
    import verity.netlock
    verity.netlock.install()

Or set VERITY_NETLOCK=1 in the environment and import verity.bootstrap
which calls install() automatically.
"""
from __future__ import annotations

import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

VERITY_ROOT = Path(__file__).resolve().parent


class NetworkLockError(RuntimeError):
    """Raised when a network call targets a non-allowlisted destination."""


def _load_allowlist() -> set[str]:
    """Read network_allowlist from verity/providers.yaml. Minimal parser."""
    text = (VERITY_ROOT / "providers.yaml").read_text()
    hosts: set[str] = set()
    in_section = False
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].rstrip()
        if not stripped:
            continue
        if stripped.startswith("network_allowlist:"):
            in_section = True
            continue
        if in_section:
            if not stripped.startswith("  - "):
                # End of list (next top-level key)
                if not stripped.startswith(" "):
                    in_section = False
                continue
            item = stripped[4:].strip().split()[0]
            if item:
                hosts.add(item.lower())
    return hosts


def _resolve(host: str) -> str:
    """Resolve a hostname to its primary IP. Returns input if already an IP."""
    try:
        return socket.gethostbyname(host)
    except socket.gaierror:
        return host


def _check_destination(url_or_host: str, allowlist: set[str]) -> None:
    """Raise NetworkLockError if the destination is not allowed.

    Strategy: when install() is called, we pre-resolve every allowlisted
    hostname to its current IP set and add those IPs to the allowlist.
    That way, if a library resolves DNS before calling urlopen (so we
    receive an IP literal rather than the hostname), we can still match.

    We also accept hostname literals directly against the allowlist, so
    code paths that pass the original hostname work too.
    """
    parsed = urlparse(url_or_host if "://" in url_or_host else f"http://{url_or_host}")
    host = (parsed.hostname or "").lower()
    if not host:
        raise NetworkLockError(f"empty host in {url_or_host!r}")

    # Localhost and private IPs are always OK
    if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or _is_private(host):
        return

    # Direct match: hostname or IP literal in allowlist
    if host in allowlist:
        return

    # Try reverse DNS in case the destination is an IP literal that
    # reverse-resolves to an allowlisted hostname.
    if _is_ip(host):
        try:
            canonical, _, _ = socket.gethostbyaddr(host)
            if canonical.lower().rstrip(".") in allowlist:
                return
        except socket.herror:
            pass

    # If we get here, the destination is not in the allowlist. The
    # pre-resolved IP set was already merged into allowlist at install()
    # time, so if this host's IP is on the allowlist, the direct match
    # above caught it. Reaching here means the host is genuinely unknown.
    raise NetworkLockError(
        f"network egress denied: {host!r} not in Verity allowlist. "
        f"Run `verity allow {host}` to permit."
    )


def _is_ip(s: str) -> bool:
    try:
        socket.inet_aton(s)
        return True
    except OSError:
        return False


def _is_private(s: str) -> bool:
    """RFC1918 + loopback. Used so local-Ollama configs don't need allowlist entries."""
    if not _is_ip(s):
        return False
    parts = [int(p) for p in s.split(".")]
    if parts[0] == 10:
        return True
    if parts[0] == 172 and 16 <= parts[1] <= 31:
        return True
    if parts[0] == 192 and parts[1] == 168:
        return True
    if parts[0] == 127:
        return True
    return False


def _host_from_request(req) -> str:
    """Extract host:port from a urllib.request.Request."""
    url = req.full_url if hasattr(req, "full_url") else str(req)
    parsed = urlparse(url)
    return parsed.hostname or ""


_installed = False


def install() -> None:
    """Monkeypatch stdlib + popular libs to enforce the allowlist. Idempotent."""
    global _installed
    if _installed:
        return

    allowlist = _load_allowlist()

    # Pre-resolve every allowlisted hostname to its current IPs and add
    # those IPs to the allowlist. This lets us accept IP literals (which
    # most HTTP libraries pass after their own DNS resolution) by matching
    # against the pre-resolved set.
    for entry in list(allowlist):
        if _is_ip(entry) or entry in ("localhost", "127.0.0.1", "::1"):
            continue
        try:
            infos = socket.getaddrinfo(entry, None)
        except socket.gaierror:
            continue
        for info in infos:
            # getaddrinfo returns (family, type, proto, canonname, sockaddr)
            sockaddr = info[4]
            ip = sockaddr[0]
            if isinstance(ip, bytes):
                ip = ip.decode("ascii", errors="replace")
            # Strip IPv6 zone id suffix
            ip = ip.split("%")[0]
            allowlist.add(ip)

    # ── urllib.request.urlopen ─────────────────────────────────────
    try:
        import urllib.request as _ur
        _orig_urlopen = _ur.urlopen

        def _locked_urlopen(url, data=None, *args, **kwargs):
            target = url.full_url if hasattr(url, "full_url") else url
            _check_destination(target, allowlist)
            return _orig_urlopen(url, data, *args, **kwargs)

        _ur.urlopen = _locked_urlopen

        # Also patch Request to add a no-op wrapper that pre-validates
        _orig_Request = _ur.Request

        class _LockedRequest(_orig_Request):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                _check_destination(self.full_url, allowlist)

        _ur.Request = _LockedRequest
    except ImportError:
        pass

    # ── httpx ───────────────────────────────────────────────────────
    try:
        import httpx as _httpx

        _orig_httpx_get = _httpx.get
        _orig_httpx_post = _httpx.post

        def _locked_httpx(method_name, orig):
            def _fn(url, *args, **kwargs):
                _check_destination(url, allowlist)
                return orig(url, *args, **kwargs)
            _fn.__name__ = f"locked_{method_name}"
            return _fn

        _httpx.get = _locked_httpx("get", _orig_httpx_get)
        _httpx.post = _locked_httpx("post", _orig_httpx_post)

        # Also patch Client.send
        _orig_send = _httpx.Client.send

        def _locked_send(self, request, *args, **kwargs):
            _check_destination(str(request.url), allowlist)
            return _orig_send(self, request, *args, **kwargs)

        _httpx.Client.send = _locked_send
    except ImportError:
        pass

    # ── requests ────────────────────────────────────────────────────
    try:
        import requests as _req

        def _wrap(orig, name):
            def _fn(url, *args, **kwargs):
                _check_destination(url, allowlist)
                return orig(url, *args, **kwargs)
            _fn.__name__ = f"locked_{name}"
            return _fn

        _req.get = _wrap(_req.get, "get")
        _req.post = _wrap(_req.post, "post")
        _req.put = _wrap(_req.put, "put")
        _req.patch = _wrap(_req.patch, "patch")
        _req.delete = _wrap(_req.delete, "delete")
        _req.head = _wrap(_req.head, "head")

        # Session.send
        _orig_session_send = _req.Session.send

        def _locked_session_send(self, request, *args, **kwargs):
            _check_destination(request.url, allowlist)
            return _orig_session_send(self, request, *args, **kwargs)

        _req.Session.send = _locked_session_send
    except ImportError:
        pass

    # ── aiohttp.ClientSession ───────────────────────────────────────
    try:
        import aiohttp as _aio

        _orig_aio_request = _aio.ClientSession._request

        async def _locked_aio_request(self, method, url, *args, **kwargs):
            _check_destination(url, allowlist)
            return await _orig_aio_request(self, method, url, *args, **kwargs)

        _aio.ClientSession._request = _locked_aio_request
    except ImportError:
        pass

    # ── websockets.connect ──────────────────────────────────────────
    try:
        import websockets as _ws

        _orig_ws_connect = _ws.connect

        def _locked_ws_connect(uri, *args, **kwargs):
            _check_destination(uri, allowlist)
            return _orig_ws_connect(uri, *args, **kwargs)

        _ws.connect = _locked_ws_connect
    except ImportError:
        pass

    # ── socket.socket.connect (lowest-level belt-and-suspenders) ───
    _orig_sock_connect = socket.socket.connect

    def _locked_sock_connect(self, address):
        # address is (host, port) where host may be a string or bytes
        host = address[0]
        if isinstance(host, bytes):
            host = host.decode("ascii", errors="replace")
        # Skip private/local addresses (already allowed above)
        if host in ("127.0.0.1", "::1", "0.0.0.0") or _is_private(host):
            return _orig_sock_connect(self, address)
        _check_destination(host, allowlist)
        return _orig_sock_connect(self, address)

    socket.socket.connect = _locked_sock_connect

    _installed = True


def uninstall() -> None:
    """Reverse the monkeypatches. Useful for tests."""
    global _installed
    if not _installed:
        return
    # The originals are not stored separately; in practice, install() is
    # idempotent and re-running the test session in a fresh interpreter is
    # the cleanest way to "uninstall." This is a stub for completeness.
    _installed = False


if __name__ == "__main__":
    # Smoke test when run directly
    install()
    print("netlock installed")
    print(f"allowlist: {_load_allowlist()}")

    # Try a denied host
    try:
        import urllib.request
        urllib.request.urlopen("https://portal.nousresearch.com/api/test", timeout=2)
        print("FAIL: blocked host was not blocked")
    except NetworkLockError as e:
        print(f"OK: blocked host refused: {e}")

    # Try an allowed host (should not raise from netlock — may still fail
    # for network reasons, but not NetworkLockError)
    try:
        import urllib.request
        urllib.request.urlopen("https://api.minimax.io/v1/models", timeout=2)
        print("OK: allowed host accepted by netlock")
    except NetworkLockError as e:
        print(f"FAIL: allowed host was blocked: {e}")
    except Exception as e:
        print(f"OK: allowed host passed netlock (other error: {type(e).__name__})")
