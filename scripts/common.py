#!/usr/bin/env python3
"""توابع مشترک: retry، dedup هوشمند، اعتبارسنجی URI."""
import hashlib
import re
import time
import urllib.parse
from typing import Optional

import requests


# ============================================================
# Retry با Backoff
# ============================================================
def request_with_retry(
    session: requests.Session,
    url: str,
    *,
    max_retries: int = 4,
    base_delay: float = 1.5,
    timeout: int = 20,
    **kwargs,
) -> Optional[requests.Response]:
    """درخواست با retry برای 429/5xx و مدیریت هدرهای rate limit."""
    for attempt in range(max_retries):
        try:
            resp = session.get(url, timeout=timeout, **kwargs)

            if resp.status_code == 429:
                reset = resp.headers.get("X-RateLimit-Reset")
                if reset:
                    wait = max(0, int(reset) - int(time.time())) + 2
                    wait = min(wait, 60)
                else:
                    wait = base_delay * (2 ** attempt)
                print(f"⚠️ 429 Rate limit، صبر {wait}s...", flush=True)
                time.sleep(wait)
                continue

            if 500 <= resp.status_code < 600:
                wait = base_delay * (2 ** attempt)
                print(f"⚠️ {resp.status_code}، retry در {wait:.1f}s...", flush=True)
                time.sleep(wait)
                continue

            remaining = resp.headers.get("X-RateLimit-Remaining")
            if remaining is not None and int(remaining) < 5:
                print(f"⚠️ فقط {remaining} درخواست تا rate limit مانده", flush=True)

            return resp

        except (requests.ConnectionError, requests.Timeout) as e:
            wait = base_delay * (2 ** attempt)
            print(f"⚠️ {type(e).__name__}، retry در {wait:.1f}s...", flush=True)
            time.sleep(wait)

    return None


# ============================================================
# Dedup هوشمند
# ============================================================
def normalize_link(link: str) -> str:
    """نرمال‌سازی لینک برای dedup."""
    try:
        u = urllib.parse.urlparse(link.strip())
        scheme = u.scheme.lower()
        host = (u.hostname or "").lower()
        port = u.port
        username = u.username or ""

        params = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        params = sorted(
            [(k, v) for k, v in params if k.lower() not in ("tag", "name", "remarks")]
        )
        query = urllib.parse.urlencode(params)

        return f"{scheme}://{username}@{host}:{port}?{query}"
    except Exception:
        return link.strip()


def dedup_links(links: list[str]) -> tuple[list[str], int]:
    """حذف تکراری‌ها با نرمال‌سازی. برمی‌گرداند (لیست یکتا، تعداد حذف‌شده)."""
    seen: dict[str, str] = {}
    result: list[str] = []

    for link in links:
        key = normalize_link(link)
        h = hashlib.sha256(key.encode()).hexdigest()
        if h not in seen:
            seen[h] = link
            result.append(link)

    return result, len(links) - len(result)


# ============================================================
# اعتبارسنجی ساختاری VLESS
# ============================================================
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

# regex اصلی برای لینک VLESS استاندارد
VLESS_FULL_RE = re.compile(
    r"^vless://"
    r"(?P<uuid>[^@/?#]+)"
    r"@"
    r"(?P<host>\[[0-9a-fA-F:]+\]|[^:@/?#]+)"
    r":(?P<port>\d+)"
    r"(?P<query>\?[^#]*)?"
    r"(?P<fragment>#.*)?$",
    re.IGNORECASE,
)


def clean_link(link: str) -> str:
    """پاکسازی کاراکترهای اضافی از ابتدا/انتها."""
    if not link:
        return ""
    # کاراکترهای رایج که regex ممکن است گرفته باشد
    return link.strip().strip("<>\"'` \t\r\n")


def validate_vless(link: str) -> tuple[bool, str]:
    """
    بررسی ساختار VLESS بدون اتصال شبکه.
    برمی‌گرداند: (معتبر؟، دلیل)
    """
    link = clean_link(link)
    if not link:
        return False, "empty"

    if not link.lower().startswith("vless://"):
        return False, "not_vless"

    match = VLESS_FULL_RE.match(link)
    if not match:
        return False, "regex_mismatch"

    uuid = match.group("uuid")
    host = match.group("host")
    port_str = match.group("port")
    query = (match.group("query") or "").lstrip("?")
    fragment = match.group("fragment") or ""

    # --- UUID ---
    if not uuid:
        return False, "no_uuid"

    # UUID استاندارد یا فرمت‌های غیراستاندارد رایج
    if not UUID_RE.match(uuid):
        # بعضی سرورها UUID با فرمت hex خالی (32 کاراکتر) استفاده می‌کنند
        hex_only = re.sub(r"[^0-9a-fA-F]", "", uuid)
        if len(hex_only) < 10:
            return False, "invalid_uuid"

    # --- Host ---
    if not host:
        return False, "no_host"
    # اگر با [ شروع شده، IPv6 است
    if host.startswith("["):
        if not host.endswith("]"):
            return False, "bad_ipv6"

    # --- Port ---
    try:
        port = int(port_str)
    except ValueError:
        return False, "bad_port"
    if not (1 <= port <= 65535):
        return False, "port_out_of_range"

    # --- Query params ---
    params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))

    security = params.get("security", "none").lower()
    if security not in ("none", "tls", "reality"):
        return False, f"bad_security:{security}"

    network = params.get("type", params.get("net", "tcp")).lower()
    if network not in ("tcp", "raw", "ws", "grpc", "http", "h2", "quic", "kcp"):
        return False, f"bad_network:{network}"

    if security == "reality":
        pbk = params.get("pbk", "")
        if not pbk:
            return False, "reality_without_pbk"
        sni = params.get("sni", "")
        if not sni:
            return False, "reality_without_sni"

    if security == "tls" and network == "ws":
        # WS+TLS معمولاً path یا host دارد (سخت‌گیرانه نمی‌گیریم)
        pass

    return True, "ok"


def parse_vless(link: str) -> Optional[dict]:
    """تجزیه لینک VLESS به دیکشنری برای Xray."""
    link = clean_link(link)
    match = VLESS_FULL_RE.match(link)
    if not match:
        return None

    uuid = match.group("uuid")
    host = match.group("host")
    port = int(match.group("port"))
    query = (match.group("query") or "").lstrip("?")
    params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))

    # حذف براکت IPv6
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]

    network = params.get("type", params.get("net", "tcp")).lower()
    security = params.get("security", "none").lower()
    sni = params.get("sni") or params.get("host") or host
    host_header = params.get("host", "")
    path = urllib.parse.unquote(params.get("path", "/"))
    service_name = params.get("serviceName", "")
    flow = params.get("flow", "")
    fp = params.get("fp", "")
    pbk = params.get("pbk", "")
    sid = params.get("sid", "")
    alpn_raw = params.get("alpn", "")
    alpn = alpn_raw.split(",") if alpn_raw else []
    allow_insecure = params.get("allowInsecure", "0") in ("1", "true", "True")

    return {
        "uuid": uuid,
        "host": host,
        "port": port,
        "network": network,
        "security": security,
        "sni": sni,
        "path": path,
        "host_header": host_header,
        "service_name": service_name,
        "flow": flow,
        "fp": fp,
        "pbk": pbk,
        "sid": sid,
        "alpn": alpn,
        "allowInsecure": allow_insecure,
    }