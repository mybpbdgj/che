#!/usr/bin/env python3
"""مرحله دوم: اعتبارسنجی ساختاری (بدون شبکه)."""
import argparse
import json
import sys
from collections import Counter

from common import validate_vless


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
        ok, reason = validate_vless(ln)
        if ok:
            valid.append(ln)
        else:
            rejected.append({"link": ln, "reason": reason})
            reasons[reason] += 1

    with open(args.out, "w") as f:
        json.dump(valid, f, indent=2)
    with open(args.reject_out, "w") as f:
        json.dump(rejected, f, indent=2)

    print(f"✅ معتبر: {len(valid)} / {len(links)}", file=sys.stderr)
    print(f"❌ رد شده: {len(rejected)}", file=sys.stderr)
    for r, c in reasons.most_common():
        print(f"   {r}: {c}", file=sys.stderr)


if __name__ == "__main__":
    main()