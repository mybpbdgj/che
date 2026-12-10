#!/usr/bin/env python3
"""اعتبارسنجی ساختاری لینک‌ها؛ بدون اتصال شبکه."""
import argparse
import json
import os
import sys
from collections import Counter

from common import clean_link, dedup_links, validate_vless


def load_links(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("ورودی JSON باید آرایه‌ای از لینک‌ها باشد")
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--reject-out", default="data/links_rejected.json")
    args = ap.parse_args()

    links = load_links(args.input)
    valid, rejected = [], []
    reasons = Counter()
    for raw in links:
        cleaned = clean_link(raw)
        ok, reason = validate_vless(cleaned)
        if ok:
            valid.append(cleaned)
        else:
            rejected.append({"link": raw if isinstance(raw, str) else str(raw), "reason": reason})
            reasons[reason] += 1

    unique_valid, duplicate_count = dedup_links(valid)
    for path in (args.out, args.reject_out):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(unique_valid, f, indent=2, ensure_ascii=False)
    with open(args.reject_out, "w", encoding="utf-8") as f:
        json.dump(rejected, f, indent=2, ensure_ascii=False)

    print(f"ورودی: {len(links)} | معتبر یکتا: {len(unique_valid)} | ردشده: {len(rejected)} | تکراری معتبر: {duplicate_count}", file=sys.stderr)
    for reason, count in reasons.most_common():
        print(f"  {reason}: {count}", file=sys.stderr)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"خطای validate: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
