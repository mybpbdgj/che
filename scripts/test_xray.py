#!/usr/bin/env python3
"""تست واقعی VLESS با Xray. خروجی: TXT + JSON + report."""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

TEST_URL = "http://www.gstatic.com/generate_204"
MAX_LATENCY_MS = 3000


def parse_vless(link):
    try:
        u = urllib.parse.urlparse(link)
        if u.scheme != "vless" or not u.username or not u.hostname or not u.port:
            return None
        params = dict(urllib.parse.parse_qsl(u.query))
        return {
            "uuid": u.username, "host": u.hostname, "port": u.port,
            "network": params.get("type", "tcp"),
            "security": params.get("security", "none"),
            "sni": params.get("sni") or params.get("host") or u.hostname,
            "path": urllib.parse.unquote(params.get("path", "/")),
            "host_header": params.get("host", ""),
            "service_name": params.get("serviceName", ""),
            "flow": params.get("flow", ""),
            "fp": params.get("fp", ""),
            "pbk": params.get("pbk", ""),
            "sid": params.get("sid", ""),
            "alpn": params.get("alpn", "").split(",") if params.get("alpn") else [],
            "allowInsecure": params.get("allowInsecure", "0") == "1",
        }
    except Exception:
        return None


def build_config(cfg, socks_port):
    stream = {"network": cfg["network"], "security": cfg["security"]}

    if cfg["security"] == "tls":
        stream["tlsSettings"] = {"serverName": cfg["sni"], "allowInsecure": cfg["allowInsecure"]}
        if cfg["alpn"]:
            stream["tlsSettings"]["alpn"] = cfg["alpn"]
        if cfg["fp"]:
            stream["tlsSettings"]["fingerprint"] = cfg["fp"]
    elif cfg["security"] == "reality":
        stream["realitySettings"] = {
            "serverName": cfg["sni"], "fingerprint": cfg["fp"] or "chrome",
            "publicKey": cfg["pbk"], "shortId": cfg["sid"], "spiderX": "/",
        }

    if cfg["network"] == "ws":
        stream["wsSettings"] = {
            "path": cfg["path"] or "/",
            "headers": {"Host": cfg["host_header"] or cfg["sni"]},
        }
    elif cfg["network"] == "grpc":
        stream["grpcSettings"] = {"serviceName": cfg["service_name"]}
    elif cfg["network"] in ("tcp", "raw") and cfg["host_header"]:
        stream["tcpSettings"] = {
            "header": {"type": "http", "request": {"headers": {"Host": [cfg["host_header"]]}}},
        }

    user = {"id": cfg["uuid"], "encryption": "none"}
    if cfg["flow"]:
        user["flow"] = cfg["flow"]

    return {
        "log": {"loglevel": "error"},
        "inbounds": [{
            "listen": "127.0.0.1", "port": socks_port, "protocol": "socks",
            "settings": {"auth": "noauth", "udp": False},
        }],
        "outbounds": [{
            "protocol": "vless",
            "settings": {"vnext": [{"address": cfg["host"], "port": cfg["port"], "users": [user]}]},
            "streamSettings": stream,
        }],
    }


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close()
    return p


def test_one(link, xray_path, timeout):
    cfg = parse_vless(link)
    if not cfg:
        return link, False, "parse_error", 0

    socks_port = free_port()
    tmpdir = tempfile.mkdtemp(prefix="xray_")
    cfg_path = os.path.join(tmpdir, "config.json")
    with open(cfg_path, "w") as f:
        json.dump(build_config(cfg, socks_port), f)

    proc = None
    try:
        proc = subprocess.Popen(
            [xray_path, "-c", cfg_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(20):
            if proc.poll() is not None:
                return link, False, "xray_crash", 0
            try:
                with socket.create_connection(("127.0.0.1", socks_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        else:
            return link, False, "socks_timeout", 0

        proxies = {"http": f"socks5h://127.0.0.1:{socks_port}",
                   "https": f"socks5h://127.0.0.1:{socks_port}"}
        t0 = time.time()
        try:
            r = requests.get(TEST_URL, proxies=proxies, timeout=timeout, allow_redirects=False)
            latency = int((time.time() - t0) * 1000)
            if r.status_code in (200, 204):
                if latency > MAX_LATENCY_MS:
                    return link, False, f"slow_{latency}ms", latency
                return link, True, "ok", latency
            return link, False, f"http_{r.status_code}", latency
        except requests.exceptions.Timeout:
            return link, False, "timeout", int((time.time() - t0) * 1000)
        except requests.exceptions.ProxyError:
            return link, False, "proxy_error", 0
        except Exception as e:
            return link, False, f"err_{type(e).__name__}", 0
    finally:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
        shutil.rmtree(tmpdir, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--xray", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--out", required=True)
    ap.add_argument("--json-out", required=True)
    ap.add_argument("--report", required=True)
    args = ap.parse_args()

    with open(args.input) as f:
        links = json.load(f)

    print(f"🧪 تست {len(links)} کانفیگ با {args.workers} worker", file=sys.stderr)
    healthy, dead = [], []

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futures = {ex.submit(test_one, ln, args.xray, args.timeout): ln for ln in links}
        for i, fut in enumerate(as_completed(futures), 1):
            link, ok, reason, latency = fut.result()
            if ok:
                healthy.append({"link": link, "latency_ms": latency})
            else:
                dead.append({"link": link, "reason": reason})
            if i % 20 == 0:
                print(f"  {i}/{len(links)} — سالم: {len(healthy)}", file=sys.stderr)

    # مرتب‌سازی سالم‌ها بر اساس سرعت
    healthy.sort(key=lambda x: x["latency_ms"])

    os.makedirs(os.path.dirname(args.out), exist_ok=True)

    # TXT (برای ساب)
    with open(args.out, "w") as f:
        for h in healthy:
            f.write(h["link"] + "\n")

    # JSON (با متادیتا)
    with open(args.json_out, "w") as f:
        json.dump(healthy, f, indent=2, ensure_ascii=False)

    # Report
    report = {
        "tested": len(links),
        "healthy": len(healthy),
        "dead": len(dead),
        "healthy_ratio": round(len(healthy) / max(len(links), 1), 3),
        "avg_latency_ms": int(sum(h["latency_ms"] for h in healthy) / len(healthy)) if healthy else 0,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dead_samples": dead[:30],
    }
    with open(args.report, "w") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)

    print(f"\n✅ {len(healthy)} سالم / {len(dead)} ناموفق", file=sys.stderr)


if __name__ == "__main__":
    main()