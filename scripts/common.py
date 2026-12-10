#!/usr/bin/env python3
"""توابع مشترک: retry، dedup و اعتبارسنجی لینک‌های VLESS."""
from __future__ import annotations

import hashlib
import ipaddress
import random
import re
import time
import urllib.parse
import uuid as uuidlib
from typing import Optional

import requests


RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def _retry_after_seconds(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, min(float(value), 120.0))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime
        from datetime import datetime, timezone
        dt = parsedate_to_datetime(value)
        return max(0.0, min((dt - datetime.now(timezone.utc)).total_seconds(), 120.0))
    except Exception:
        return None


def request_with_retry(
    session: requests.Session,
    url: str,
    *,
    max_retries: int = 4,
    base_delay: float = 1.5,
    timeout: int = 20,
    **kwargs,
) -> Optional[requests.Response]:
    """GET با backoff، jitter و پشتیبانی Retry-After و GitHub rate limit."""
    attempts = max(1, int(max_retries))
    for attempt in range(attempts):
        try:
            resp = session.get(url, timeout=timeout, **kwargs)
            retryable = resp.status_code in RETRYABLE_STATUS

            # GitHub گاهی Rate limit را با 403 اعلام می‌کند.
            if resp.status_code == 403:
                remaining = resp.headers.get("X-RateLimit-Remaining")
                if remaining == "0" or "rate limit" in resp.text.lower():
                    retryable = True

            if not retryable or attempt == attempts - 1:
                return resp

            wait = _retry_after_seconds(resp.headers.get("Retry-After"))
            if wait is None and resp.status_code == 403:
                reset = resp.headers.get("X-RateLimit-Reset")
                try:
                    wait = max(0.0, min(float(reset) - time.time() + 1.0, 120.0))
                except (TypeError, ValueError):
                    wait = None
            if wait is None:
                wait = min(base_delay * (2 ** attempt), 60.0)
            wait += random.uniform(0.0, min(1.0, wait * 0.15))
            print(f"⚠️ HTTP {resp.status_code}; retry در {wait:.1f}s", flush=True)
            resp.close()
            time.sleep(wait)

        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == attempts - 1:
                print(f"⚠️ درخواست ناموفق: {type(exc).__name__}", flush=True)
                return None
            wait = min(base_delay * (2 ** attempt), 60.0)
            wait += random.uniform(0.0, min(1.0, wait * 0.15))
            print(f"⚠️ {type(exc).__name__}; retry در {wait:.1f}s", flush=True)
            time.sleep(wait)
    return None


def clean_link(link: str) -> str:
    if not isinstance(link, str):
        return ""
    return link.strip().strip("<>\"'` \t\r\n,;)]}")


def normalize_link(link: str) -> str:
    """کلید Dedup؛ نام نمایشی حذف می‌شود ولی پارامترهای اتصال حفظ می‌شوند."""
    link = clean_link(link)
    try:
        u = urllib.parse.urlsplit(link)
        if u.scheme.lower() != "vless":
            return link
        host = (u.hostname or "").lower()
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
        port = u.port
        user = urllib.parse.unquote(u.username or "")
        params = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        ignored = {"name", "remarks", "remark", "tag"}
        # مقادیر تکراری حفظ می‌شوند؛ فقط ترتیب پارامترها نرمال می‌شود.
        params = sorted((k, v) for k, v in params if k.lower() not in ignored)
        query = urllib.parse.urlencode(params, doseq=True)
        host_part = f"[{host}]" if ":" in host else host
        return f"vless://{user}@{host_part}:{port or ''}?{query}"
    except Exception:
        return link


def dedup_links(links: list[str]) -> tuple[list[str], int]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in links:
        link = clean_link(raw)
        if not link:
            continue
        key = hashlib.sha256(normalize_link(link).encode("utf-8")).hexdigest()
        if key not in seen:
            seen.add(key)
            result.append(link)
    return result, len(links) - len(result)


def _valid_uuid(value: str) -> bool:
    try:
        uuidlib.UUID(value)
        return True
    except (ValueError, AttributeError, TypeError):
        # فرمت بدون خط تیره نیز در برخی اشتراک‌ها دیده می‌شود.
        return bool(re.fullmatch(r"[0-9a-fA-F]{32}", value))


def parse_vless(link: str) -> Optional[dict]:
    """تجزیه URI استاندارد VLESS؛ در صورت ساختار نامعتبر None برمی‌گرداند."""
    link = clean_link(link)
    try:
        u = urllib.parse.urlsplit(link)
        if u.scheme.lower() != "vless" or not u.netloc or not u.username:
            return None
        host = u.hostname
        port = u.port
        user = urllib.parse.unquote(u.username)
        if not host or not port or not (1 <= port <= 65535) or not _valid_uuid(user):
            return None
        params_list = urllib.parse.parse_qsl(u.query, keep_blank_values=True)
        params = {}
        for key, value in params_list:
            params[key] = value

        network = (params.get("type") or params.get("net") or "tcp").lower()
        aliases = {"h2": "http", "httpupgrade": "httpupgrade", "splithttp": "xhttp"}
        network = aliases.get(network, network)
        security = (params.get("security") or "none").lower()

        # فقط transportهایی پذیرفته می‌شوند که در این تستر پیکربندی شده‌اند.
        if network not in {"tcp", "raw", "ws", "grpc", "http", "httpupgrade", "xhttp"}:
            return None
        if security not in {"none", "tls", "reality"}:
            return None

        sni = params.get("sni") or params.get("serverName") or params.get("host") or host
        host_header = params.get("host", "")
        path = urllib.parse.unquote(params.get("path", "/")) or "/"
        service_name = params.get("serviceName", "")
        flow = params.get("flow", "")
        fp = params.get("fp", "")
        pbk = params.get("pbk", "")
        sid = params.get("sid", "")
        alpn = [x.strip() for x in params.get("alpn", "").split(",") if x.strip()]
        allow_insecure = params.get("allowInsecure", "0").lower() in {"1", "true"}

        if security == "reality" and (not pbk or not sni):
            return None
        if flow and flow != "xtls-rprx-vision":
            return None
        if flow == "xtls-rprx-vision" and network not in {"tcp", "raw"}:
            return None

        return {
            "uuid": user, "host": host, "port": port, "network": network,
            "security": security, "sni": sni, "path": path,
            "host_header": host_header, "service_name": service_name,
            "flow": flow, "fp": fp, "pbk": pbk, "sid": sid,
            "alpn": alpn, "allowInsecure": allow_insecure,
            "encryption": params.get("encryption", "none"),
        }
    except (ValueError, UnicodeError):
        return None


def validate_vless(link: str) -> tuple[bool, str]:
    link = clean_link(link)
    if not link:
        return False, "empty"
    if not link.lower().startswith("vless://"):
        return False, "not_vless"
    try:
        u = urllib.parse.urlsplit(link)
        if not u.username:
            return False, "no_uuid"
        if not _valid_uuid(urllib.parse.unquote(u.username)):
            return False, "invalid_uuid"
        if not u.hostname:
            return False, "no_host"
        try:
            port = u.port
        except ValueError:
            return False, "bad_port"
        if port is None:
            return False, "no_port"
        if not 1 <= port <= 65535:
            return False, "port_out_of_range"
        if ":" in u.netloc and "[" in u.netloc:
            try:
                ipaddress.IPv6Address(u.hostname)
            except ValueError:
                return False, "bad_ipv6"

        params = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
        security = (params.get("security") or "none").lower()
        if security not in {"none", "tls", "reality"}:
            return False, f"bad_security:{security}"
        network = (params.get("type") or params.get("net") or "tcp").lower()
        if network not in {"tcp", "raw", "ws", "grpc", "http", "h2", "httpupgrade", "xhttp", "splithttp"}:
            return False, f"unsupported_network:{network}"
        if security == "reality":
            if not params.get("pbk"):
                return False, "reality_without_pbk"
            if not (params.get("sni") or params.get("serverName") or params.get("host")):
                return False, "reality_without_sni"
        if params.get("flow") and params["flow"] != "xtls-rprx-vision":
            return False, "unsupported_flow"
        if params.get("flow") == "xtls-rprx-vision" and network not in {"tcp", "raw"}:
            return False, "flow_network_mismatch"
        if parse_vless(link) is None:
            return False, "unsupported_or_malformed_config"
        return True, "ok"
    except ValueError:
        return False, "malformed_uri"
