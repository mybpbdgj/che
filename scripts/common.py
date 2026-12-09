#!/usr/bin/env python3
"""توابع مشترک: retry، dedup هوشمند، اعتبارسنجی URI."""
import hashlib
import time
import urllib.parse
from typing import Optional

import requests


# ============ Retry با Backoff ============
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

            # اگر به rate limit خوردیم، صبر می‌کنیم
            if resp.status_code == 429:
                reset = resp.headers.get("X-RateLimit-Reset")
                if reset:
                    wait = max(0, int(reset) - int(time.time())) + 2
                    wait = min(wait, 60)  # حداکثر ۶۰ ثانیه صبر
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

            # هشدار rate limit باقی‌مانده
            remaining = resp.headers.get("X-RateLimit-Remaining")
            if remaining is not None and int(remaining) < 5:
                print(f"⚠️ فقط {remaining} درخواست تا rate limit مانده", flush=True)

            return resp

        except (requests.ConnectionError, requests.Timeout) as e:
            wait = base_delay * (2 ** attempt)
            print(f"⚠️ {type(e).__name__}، retry در {wait:.1f}s...", flush=True)
            time.sleep(wait)

    return None


# ============ Dedup هوشمند ============
def normalize_link(link: str) -> str:
    """
    نرمال‌سازی لینک برای dedup:
    - مرتب کردن پارامترهای query
    - حذف fragment (#name) که باعث تکرار کاذب می‌شود
    - یکسان‌سازی حروف کوچک/بزرگ در scheme و host
    """
    try:
        u = urllib.parse.urlparse(link.strip())
        scheme = u.scheme.lower()
        host = (u.hostname or "").lower()
        port = u.port
        username = u.username or ""

        # پارامترهای query را مرتب کن (به جز tag که برای نمایش است)
        params = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        params = sorted([(k, v) for k, v in params if k.lower() not in ("tag", "name", "remarks")])
        query = urllib.parse.urlencode(params)

        return f"{scheme}://{username}@{host}:{port}?{query}"
    except Exception:
        return link.strip()


def dedup_links(links: list[str]) -> tuple[list[str], int]:
    """
    حذف تکراری‌ها با نرمال‌سازی.
    برمی‌گرداند: (لیست یکتا، تعداد حذف‌شده)
    """
    seen: dict[str, str] = {}  # normalized_hash → اولین لینک اصلی
    result: list[str] = []

    for link in links:
        key = normalize_link(link)
        h = hashlib.sha256(key.encode()).hexdigest()
        if h not in seen:
            seen[h] = link
            result.append(link)

    return result, len(links) - len(result)


# ============ اعتبارسنجی ساختاری دقیق ============
def validate_vless(link: str) -> tuple[bool, str]:
    """
    بررسی ساختار VLESS بدون اتصال شبکه.
    برمی‌گرداند: (معتبر؟، دلیل)
    """
    try:
        u = urllib.parse.urlparse(link.strip())
    except Exception as e:
        return False, f"parse_error:{type(e).__name__}"

    if u.scheme != "vless":
        return False, "not_vless"

    # بررسی UUID
    uuid = u.username
    if not uuid:
        return False, "no_uuid"
    # UUID: 8-4-4-4-12 hex یا فرمت جدید (هر رشته)
    import re
    if not re.match(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$", uuid):
        # بعضی کانفیگ‌ها UUID غیراستاندارد دارند؛ هشدار می‌دهیم ولی رد نمی‌کنیم
        if len(uuid) < 10:
            return False, "invalid_uuid"

    # بررسی host و port
    host = u.hostname
    port = u.port
    if not host:
        return False, "no_host"
    if not port or not (1 <= port <= 65535):
        return False, "invalid_port"

    # بررسی پارامترها
    params = dict(urllib.parse.parse_qsl(u.query))
    security = params.get("security", "none").lower()
    if security not in ("none", "tls", "reality"):
        return False, f"bad_security:{security}"

    network = params.get("type", "tcp").lower()
    if network not in ("tcp", "ws", "grpc", "http", "h2", "quic", "kcp", "raw"):
        return False, f"bad_network:{network}"

    # Reality باید pbk داشته باشد
    if security == "reality" and not params.get("pbk"):
        return False, "reality_without_pbk"

    # WS باید path یا host داشته باشد (معمولاً)
    # (سخت‌گیرانه نمی‌گیریم چون بعضی سرورها با path پیش‌فرض کار می‌کنند)

    return True, "ok"