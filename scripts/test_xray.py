#!/usr/bin/env python3
"""تست اتصال VLESS با Xray؛ خروجی سالم، کند و ناموفق به‌صورت مجزا."""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

from common import parse_vless

TEST_URL = "https://www.gstatic.com/generate_204"
MAX_LATENCY_MS = 3000
HTTP_OK = {200, 204}


def build_config(cfg, socks_port):
    stream = {"network": cfg["network"], "security": cfg["security"]}
    if cfg["security"] == "tls":
        tls = {"serverName": cfg["sni"], "allowInsecure": cfg["allowInsecure"]}
        if cfg["alpn"]:
            tls["alpn"] = cfg["alpn"]
        if cfg["fp"]:
            tls["fingerprint"] = cfg["fp"]
        stream["tlsSettings"] = tls
    elif cfg["security"] == "reality":
        reality = {
            "serverName": cfg["sni"],
            "fingerprint": cfg["fp"] or "chrome",
            "publicKey": cfg["pbk"],
            "shortId": cfg["sid"],
            "spiderX": "/",
        }
        stream["realitySettings"] = reality

    net = cfg["network"]
    if net == "ws":
        stream["wsSettings"] = {
            "path": cfg["path"],
            "headers": {"Host": cfg["host_header"] or cfg["sni"]},
        }
    elif net == "grpc":
        stream["grpcSettings"] = {"serviceName": cfg["service_name"], "multiMode": False}
    elif net in {"http", "xhttp"}:
        stream["httpSettings" if net == "http" else "xhttpSettings"] = {
            "path": cfg["path"],
            "host": [cfg["host_header"]] if cfg["host_header"] else [],
        }
    elif net == "httpupgrade":
        stream["httpupgradeSettings"] = {
            "path": cfg["path"],
            "host": cfg["host_header"] or cfg["sni"],
        }
    elif net in {"tcp", "raw"} and cfg["host_header"]:
        stream["tcpSettings"] = {
            "header": {
                "type": "http",
                "request": {"headers": {"Host": [cfg["host_header"]]}},
            }
        }

    user = {"id": cfg["uuid"], "encryption": cfg["encryption"]}
    if cfg["flow"]:
        user["flow"] = cfg["flow"]
    return {
        "log": {"loglevel": "none"},
        "inbounds": [{
            "listen": "127.0.0.1", "port": socks_port, "protocol": "socks",
            "settings": {"auth": "noauth", "udp": False},
        }],
        "outbounds": [{
            "protocol": "vless",
            "settings": {"vnext": [{
                "address": cfg["host"], "port": cfg["port"], "users": [user],
            }]},
            "streamSettings": stream,
        }],
    }


def allocate_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def wait_for_socks(proc, port, startup_timeout):
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def test_one(link, xray_path, timeout, startup_timeout, max_latency):
    cfg = parse_vless(link)
    if not cfg:
        return {"link": link, "status": "invalid", "reason": "parse_error", "latency_ms": None}

    proc = None
    tmpdir = tempfile.mkdtemp(prefix="vless_xray_")
    socks_port = allocate_port()
    cfg_path = os.path.join(tmpdir, "config.json")
    try:
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(build_config(cfg, socks_port), f, ensure_ascii=False)
        proc = subprocess.Popen(
            [xray_path, "run", "-c", cfg_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if not wait_for_socks(proc, socks_port, startup_timeout):
            reason = "xray_crash" if proc.poll() is not None else "socks_startup_timeout"
            return {"link": link, "status": "failed", "reason": reason, "latency_ms": None}

        proxies = {
            "http": f"socks5h://127.0.0.1:{socks_port}",
            "https": f"socks5h://127.0.0.1:{socks_port}",
        }
        start = time.monotonic()
        try:
            response = requests.get(
                TEST_URL, proxies=proxies, timeout=timeout,
                allow_redirects=False, headers={"Cache-Control": "no-cache"},
            )
            latency = round((time.monotonic() - start) * 1000)
            if response.status_code not in HTTP_OK:
                return {"link": link, "status": "failed", "reason": f"http_{response.status_code}", "latency_ms": latency}
            status = "healthy" if latency <= max_latency else "slow"
            return {"link": link, "status": status, "reason": "ok" if status == "healthy" else "slow_response", "latency_ms": latency}
        except requests.exceptions.Timeout:
            latency = round((time.monotonic() - start) * 1000)
            return {"link": link, "status": "failed", "reason": "request_timeout", "latency_ms": latency}
        except requests.exceptions.ProxyError:
            return {"link": link, "status": "failed", "reason": "proxy_error", "latency_ms": None}
        except requests.RequestException as exc:
            return {"link": link, "status": "failed", "reason": f"request_{type(exc).__name__}", "latency_ms": None}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"link": link, "status": "failed", "reason": f"local_{type(exc).__name__}", "latency_ms": None}
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)
        shutil.rmtree(tmpdir, ignore_errors=True)


def write_json(path, data):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--xray", required=True)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--timeout", type=int, default=10)
    ap.add_argument("--startup-timeout", type=float, default=5)
    ap.add_argument("--max-latency", type=int, default=3000)
    ap.add_argument("--out", required=True, help="فهرست سالم‌ها")
    ap.add_argument("--json-out", required=True, help="جزئیات سالم‌ها")
    ap.add_argument("--slow-out", default="output/vless_slow.txt")
    ap.add_argument("--slow-json-out", default="output/vless_slow.json")
    ap.add_argument("--report", required=True)
    args = ap.parse_args()

    if args.workers < 1 or args.timeout < 1 or args.startup_timeout <= 0 or args.max_latency < 1:
        ap.error("مقادیر workers/timeout/max-latency باید مثبت باشند")

    with open(args.input, encoding="utf-8") as f:
        links = json.load(f)
    if not isinstance(links, list):
        raise ValueError("ورودی باید آرایه JSON باشد")

    print(f"🧪 تست {len(links)} کانفیگ با {args.workers} worker", file=sys.stderr)
    results = []
    if links:
        with ThreadPoolExecutor(max_workers=args.workers) as executor:
            futures = {
                executor.submit(test_one, link, args.xray, args.timeout, args.startup_timeout, args.max_latency): link
                for link in links
            }
            for index, future in enumerate(as_completed(futures), 1):
                try:
                    results.append(future.result())
                except Exception as exc:
                    results.append({
                        "link": futures[future], "status": "failed",
                        "reason": f"worker_{type(exc).__name__}", "latency_ms": None,
                    })
                if index % 20 == 0 or index == len(futures):
                    good = sum(r["status"] == "healthy" for r in results)
                    slow = sum(r["status"] == "slow" for r in results)
                    print(f"  {index}/{len(links)} | سالم: {good} | کند: {slow}", file=sys.stderr)

    healthy = sorted((r for r in results if r["status"] == "healthy"), key=lambda r: r["latency_ms"])
    slow = sorted((r for r in results if r["status"] == "slow"), key=lambda r: r["latency_ms"])
    failed = [r for r in results if r["status"] not in {"healthy", "slow"}]

    for path in (args.out, args.slow_out):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        f.writelines(r["link"] + "\n" for r in healthy)
    with open(args.slow_out, "w", encoding="utf-8") as f:
        f.writelines(r["link"] + "\n" for r in slow)

    write_json(args.json_out, healthy)
    write_json(args.slow_json_out, slow)
    report = {
        "tested": len(links),
        "healthy": len(healthy),
        "slow": len(slow),
        "failed": len(failed),
        "healthy_ratio": round(len(healthy) / max(len(links), 1), 4),
        "successful_ratio": round((len(healthy) + len(slow)) / max(len(links), 1), 4),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in healthy) / len(healthy)) if healthy else None,
        "slow_avg_latency_ms": round(sum(r["latency_ms"] for r in slow) / len(slow)) if slow else None,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "failed_samples": failed[:50],
    }
    write_json(args.report, report)
    print(f"✅ سالم: {len(healthy)} | 🐢 کند: {len(slow)} | ❌ ناموفق: {len(failed)}", file=sys.stderr)


if __name__ == "__main__":
    main()
