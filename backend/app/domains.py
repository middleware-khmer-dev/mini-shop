"""Web addresses of the shop: DNS and certificate checks, and when each domain / certificate ends.

The list is the server's own address (PUBLIC_URL), the shop websites (ALLOWED_ORIGINS) and any domain the admin adds.
Registration dates cannot be read from the internet reliably, so the admin types them in; the certificate date is
read from the live TLS handshake. Only public addresses are ever contacted.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import ssl
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import urlparse

WARN_DAYS = 30  # "ends soon" when this many days or fewer are left
MAX_DOMAINS = 20
_HOST = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")  # the last label starts with a letter, so no IP addresses


def clean_host(v: Any) -> str | None:
    """'https://www.Shop.com/path' or 'www.shop.com' -> 'www.shop.com'; None if it is not a plain domain name."""
    if not isinstance(v, str):
        return None
    h = v.strip().lower()
    if "://" in h:
        h = urlparse(h).hostname or ""
    h = h.rstrip(".")
    return h if _HOST.match(h) else None


def clean_date(v: Any) -> tuple[bool, str]:
    """(valid, 'YYYY-MM-DD'); an empty value clears the date."""
    if v in (None, ""):
        return True, ""
    if not isinstance(v, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
        return False, ""
    try:
        d = date.fromisoformat(v)
    except ValueError:
        return False, ""
    return (True, v) if 2000 <= d.year <= 2100 else (False, "")


def days_left(day: str, today: date) -> int | None:
    try:
        return (date.fromisoformat(day) - today).days if day else None
    except ValueError:
        return None


def state_of(days: int | None) -> str:
    """ok | soon | expired | unknown"""
    if days is None:
        return "unknown"
    return "expired" if days < 0 else "soon" if days <= WARN_DAYS else "ok"


# ---- the list ---------------------------------------------------------------------------------
def defaults(public_url: str, allowed_origins: list[str], request_host: str) -> list[tuple[str, str]]:
    """[(host, kind)] taken from the settings: the API server first, then the shop websites."""
    out: list[tuple[str, str]] = []
    for url, kind in [(public_url or f"https://{request_host}", "api")] + [(o, "shop") for o in allowed_origins]:
        host = clean_host(url)
        if host and all(host != h for h, _ in out):
            out.append((host, kind))
    return out


def view(host: str, kind: str, rec: dict, today: date) -> dict:
    """One row for the admin: dates, days left and the last check."""
    expires = rec.get("expires") or ""
    check = rec.get("check") or None
    out: dict[str, Any] = {"host": host, "kind": kind, "removable": kind == "custom", "expires": expires, "check": None}
    d = days_left(expires, today)
    out["daysLeft"], out["state"] = d, state_of(d)
    if check:
        ssl_info = check.get("ssl")
        if ssl_info and ssl_info.get("expires"):
            sd = days_left(ssl_info["expires"], today)
            ssl_info = {**ssl_info, "daysLeft": sd, "state": state_of(sd) if ssl_info.get("ok") else "bad"}
        elif ssl_info:
            ssl_info = {**ssl_info, "daysLeft": None, "state": "bad" if not ssl_info.get("ok") else "unknown"}
        out["check"] = {"t": check.get("t"), "dns": check.get("dns"), "ssl": ssl_info}
    return out


# ---- the checks (these are what the tests replace) ----------------------------------------------
def resolve(host: str) -> list[str]:
    """All addresses of `host`, or raise OSError."""
    seen: list[str] = []
    for fam, _t, _p, _c, sa in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        if fam in (socket.AF_INET, socket.AF_INET6) and sa[0] not in seen:
            seen.append(str(sa[0]))
    return seen


def fetch_cert(host: str, ip: str, timeout: float = 6.0) -> dict:
    """Connect to `ip` as `host` (so the name is verified) and read the certificate: {'expires': 'YYYY-MM-DD', 'issuer': str}."""
    ctx = ssl.create_default_context()
    with socket.create_connection((ip, 443), timeout=timeout) as raw, ctx.wrap_socket(raw, server_hostname=host) as tls:
        cert = tls.getpeercert() or {}
    ends = datetime.fromtimestamp(ssl.cert_time_to_seconds(cert["notAfter"]), timezone.utc).date()
    issuer = dict(x[0] for x in cert.get("issuer", ()))
    return {"expires": ends.isoformat(), "issuer": issuer.get("organizationName") or issuer.get("commonName") or ""}


def is_public(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def check_host(host: str, now_iso: str) -> dict:
    """DNS, then (for a public address) the certificate. Never raises: problems are part of the answer."""
    result: dict[str, Any] = {"t": now_iso, "dns": {"ok": False, "ips": [], "error": ""}, "ssl": None}
    try:
        ips = resolve(host)
    except OSError:
        result["dns"]["error"] = "not_found"
        return result
    public = [ip for ip in ips if is_public(ip)]
    result["dns"] = {"ok": bool(public), "ips": ips[:4], "error": "" if public else "private_address" if ips else "not_found"}
    if not public:
        return result
    try:
        cert = fetch_cert(host, public[0])
        result["ssl"] = {"ok": True, "expires": cert["expires"], "issuer": cert["issuer"], "error": ""}
    except ssl.SSLCertVerificationError:
        result["ssl"] = {"ok": False, "expires": "", "issuer": "", "error": "certificate_not_valid"}
    except ssl.SSLError:
        result["ssl"] = {"ok": False, "expires": "", "issuer": "", "error": "tls_error"}
    except (OSError, KeyError, ValueError):
        result["ssl"] = {"ok": False, "expires": "", "issuer": "", "error": "could_not_connect"}
    return result
