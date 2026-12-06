"""Security utilities for Tzone backend:
- Outbound SSRF protection (DNS + IP validation + safe redirect handler)
- Secret HTTP header masking and non-destructive masked update merging
- Short-lived HMAC signatures for browser media preview streaming
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import socket
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
from urllib.request import HTTPRedirectHandler, HTTPSHandler, HTTPHandler, OpenerDirector, Request, build_opener

MASK_TOKEN = "••••••••"

BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
    "kubernetes.default",
    "kubernetes.default.svc",
}

BENIGN_VISIBLE_HEADERS = {
    "accept",
    "accept-language",
    "cache-control",
    "content-type",
    "mcp-protocol-version",
    "user-agent",
}

SECRET_HEADER_KEYWORDS = (
    "auth",
    "token",
    "key",
    "secret",
    "password",
    "passwd",
    "cookie",
    "credential",
    "bearer",
    "session",
    "signature",
    "sig",
)


class SSRFBlockedError(ValueError):
    """Raised when an outbound URL targets a forbidden scheme, host, or IP range."""


def _check_ip_address(raw_ip: str, *, allow_loopback_test: bool = False) -> None:
    try:
        ip_obj = ipaddress.ip_address(raw_ip)
    except ValueError as exc:
        raise SSRFBlockedError(f"Invalid IP address '{raw_ip}'.") from exc

    # Unwrap IPv4-mapped IPv6 addresses such as ::ffff:127.0.0.1 or ::ffff:169.254.169.254
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if allow_loopback_test and ip_obj.is_loopback:
        return

    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_unspecified
        or ip_obj.is_reserved
        or not ip_obj.is_global
    ):
        raise SSRFBlockedError(
            f"Outbound request blocked by SSRF policy: non-public IP address ({ip_obj})."
        )

    # Explicitly block CGNAT 100.64.0.0/10 and cloud metadata 169.254.169.254 / 100.100.100.200
    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in ipaddress.ip_network("100.64.0.0/10"):
            raise SSRFBlockedError(
                f"Outbound request blocked by SSRF policy: internal CGNAT range ({ip_obj})."
            )


def validate_outbound_url(url: str, *, _allow_loopback_test: bool = False) -> str:
    """Validate an outbound HTTP/HTTPS URL against SSRF attacks.

    Blocks non-HTTP(S) schemes, credentials in URLs, internal/metadata hostnames,
    and any DNS resolution that maps to loopback, RFC1918, link-local, CGNAT, or
    non-global IPv4/IPv6 space.
    """
    if not isinstance(url, str) or not url.strip():
        raise SSRFBlockedError("URL must be a non-empty string.")

    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise SSRFBlockedError(f"Unsupported URL scheme '{scheme}'. Only http and https are allowed.")

    if parsed.username or parsed.password:
        raise SSRFBlockedError("Credentials embedded in URLs are not permitted; use HTTP headers.")

    hostname = (parsed.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise SSRFBlockedError("URL must include a valid hostname.")

    if not _allow_loopback_test:
        if hostname in BLOCKED_HOSTNAMES or hostname.endswith((".localhost", ".local", ".internal", ".lan")):
            raise SSRFBlockedError(f"Outbound request blocked by SSRF policy: forbidden host '{hostname}'.")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise SSRFBlockedError(f"Invalid port in URL: {exc}") from exc

    # Direct IP literal check first
    try:
        ipaddress.ip_address(hostname)
        _check_ip_address(hostname, allow_loopback_test=_allow_loopback_test)
        return urlunparse(parsed)
    except ValueError:
        pass

    # Resolve DNS and validate EVERY returned address
    try:
        addr_infos = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise SSRFBlockedError(f"Could not resolve hostname '{hostname}': {exc}") from exc

    if not addr_infos:
        raise SSRFBlockedError(f"Hostname '{hostname}' did not resolve to any address.")

    for family, _socktype, _proto, _canonname, sockaddr in addr_infos:
        if family in (socket.AF_INET, socket.AF_INET6) and sockaddr:
            resolved_ip = sockaddr[0]
            # Strip IPv6 scope ID if present
            if "%" in resolved_ip:
                resolved_ip = resolved_ip.split("%", 1)[0]
            _check_ip_address(resolved_ip, allow_loopback_test=_allow_loopback_test)

    return urlunparse(parsed)


class SafeSSRFRedirectHandler(HTTPRedirectHandler):
    """Validates every HTTP redirect destination against SSRF rules before following."""

    def __init__(self, *, allow_loopback_test: bool = False, max_redirects: int = 5) -> None:
        super().__init__()
        self._allow_loopback_test = allow_loopback_test
        self.max_repeats = max_redirects
        self.max_redirections = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_outbound_url(newurl, _allow_loopback_test=self._allow_loopback_test)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_safe_opener(*, _allow_loopback_test: bool = False) -> OpenerDirector:
    """Create a urllib opener that only allows HTTP/HTTPS and validates redirects."""
    return build_opener(
        HTTPHandler(),
        HTTPSHandler(),
        SafeSSRFRedirectHandler(allow_loopback_test=_allow_loopback_test),
    )


def open_safe_url(
    request: Request,
    *,
    timeout: float = 30.0,
    _allow_loopback_test: bool = False,
):
    """Validate request.full_url against SSRF and open via SafeSSRFRedirectHandler."""
    validate_outbound_url(request.full_url, _allow_loopback_test=_allow_loopback_test)
    opener = build_safe_opener(_allow_loopback_test=_allow_loopback_test)
    return opener.open(request, timeout=float(timeout))


def is_secret_header_name(name: str) -> bool:
    lowered = (name or "").strip().lower()
    if not lowered:
        return False
    if lowered in BENIGN_VISIBLE_HEADERS:
        return False
    if any(k in lowered for k in SECRET_HEADER_KEYWORDS):
        return True
    # Default-safe: mask any custom X-* or unknown header that might carry an API token
    return True


def mask_header_value(name: str, value: str) -> str:
    if not isinstance(value, str):
        value = str(value)
    if not is_secret_header_name(name):
        return value
    stripped = value.strip()
    if not stripped:
        return ""
    if stripped.lower().startswith("bearer "):
        token = stripped[7:].strip()
        if len(token) > 8:
            return f"Bearer {MASK_TOKEN}{token[-4:]}"
        return f"Bearer {MASK_TOKEN}"
    if len(stripped) > 8:
        return f"{MASK_TOKEN}{stripped[-4:]}"
    return MASK_TOKEN


def mask_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    """Return a copy of HTTP headers with sensitive values masked for UI responses."""
    if not isinstance(headers, dict):
        return {}
    masked: dict[str, str] = {}
    for k, v in headers.items():
        if not isinstance(k, str) or not k.strip():
            continue
        masked[k.strip()] = mask_header_value(k.strip(), "" if v is None else str(v))
    return masked


def merge_masked_headers(
    existing_headers: dict[str, str] | None,
    incoming_headers: dict[str, Any] | None,
) -> dict[str, str]:
    """Merge UI-submitted headers with stored headers, preserving masked secrets."""
    if incoming_headers is None:
        return dict(existing_headers or {})
    if not isinstance(incoming_headers, dict):
        return dict(existing_headers or {})

    existing = {str(k).strip(): str(v) for k, v in (existing_headers or {}).items() if str(k).strip()}
    existing_ci = {k.lower(): (k, v) for k, v in existing.items()}

    merged: dict[str, str] = {}
    for raw_k, raw_v in incoming_headers.items():
        key = str(raw_k).strip()
        if not key:
            continue
        val = "" if raw_v is None else str(raw_v)
        if MASK_TOKEN in val and key.lower() in existing_ci:
            merged[key] = existing_ci[key.lower()][1]
        else:
            merged[key] = val
    return merged


def sign_media_access(media_id: str, secret: str, ttl_seconds: int = 7200) -> tuple[str, int]:
    """Generate a short-lived HMAC signature so <img/audio/video> tags can stream media."""
    exp = int(time.time()) + max(60, int(ttl_seconds))
    msg = f"{media_id}:{exp}".encode("utf-8")
    key = hashlib.sha256(f"tzone-media:{secret}".encode("utf-8")).digest()
    sig = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return sig, exp


def verify_media_access(media_id: str, sig: str, exp_raw: str, secret: str) -> bool:
    if not sig or not exp_raw:
        return False
    try:
        exp = int(exp_raw)
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    msg = f"{media_id}:{exp}".encode("utf-8")
    key = hashlib.sha256(f"tzone-media:{secret}".encode("utf-8")).digest()
    expected = hmac.new(key, msg, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)
