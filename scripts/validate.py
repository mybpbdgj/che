#!/usr/bin/env python3
"""مرحله دوم: اعتبارسنجی ساختاری (بدون شبکه)."""
import argparse
import json
import sys
from collections import Counter

from common import validate_vless, clean_link


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--reject-out", default="data/links_rejected.json")
    args = ap.parse_args()

    with open(args.input) as f:
        links = json.load(f)

    valid, rejected = [], []
    reasons = Counter()

    for ln in links:
        cleaned = clean_link(ln)
        ok, reason = validate_vless(cleaned)
        if ok:
            valid.append(cleaned)
        else:
            rejected.append({"link": ln, "reason": reason})
            reasons[reason] += 1

    with open(args.out, "w") as f:
        json.dump(valid, f, indent=2, ensure_ascii=False)
    with open(args.reject_out, "w") as f:
        json.dump(rejected, f, indent=2, ensure_ascii=False)

    print(f"✅ معتبر: {len(valid)} / {len(links)}", file=sys.stderr)
    print(f"❌ رد شده: {len(rejected)}", file=sys.stderr)
    for r, c in reasons.most_common(10):
        print(f"   {r}: {c}", file=sys.stderr)

    # اگر هیچ لینک معتبری نبود، به‌جای شکست، فایل خالی بنویس
    if not valid:
        print("⚠️ هیچ لینک معتبری پیدا نشد. فایل خالی ذخیره شد.", file=sys.stderr)


if __name__ == "__main__":
    main()