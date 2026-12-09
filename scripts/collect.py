#!/usr/bin/env python3
"""جستجوی خودکار ریپوها، استخراج لینک‌ها با اولویت‌بندی فایل و حفظ ریپوهای موفق."""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

from common import request_with_retry, dedup_links

GITHUB_API = "https://api.github.com"

# regex دقیق برای لینک VLESS (کل لینک را یک‌جا می‌گیرد)
VLESS_RE = re.compile(
    r"vless://"
    r"[^@\s/?#<>\"']+"           # uuid
    r"@"
    r"[^:@\s/?#<>\"']+"          # host
    r":\d+"                       # :port
    r"(?:\?[^#\s<>\"']*)?"        # query (اختیاری)
    r"(?:#[^\s<>\"']*)?",         # fragment (اختیاری)
    re.IGNORECASE,
)

# اولویت‌بندی فایل‌ها
FILE_PRIORITY = [
    re.compile(r"(^|/)(config|vless|subscription|sub|nodes?|proxies|all)\.(txt|json|yaml|yml)$", re.I),
    re.compile(r"(^|/)(config|vless|sub|all)", re.I),
    re.compile(r"\.(txt|json|yaml|yml|conf|list|sub)$", re.I),
    re.compile(r"README\.md$", re.I),
]

MAX_FILE_SIZE = 2 * 1024 * 1024


def gh_headers(token):
    h = {"Accept": "application/vnd.github+json", "User-Agent": "vless-collector"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def build_queries():
    """کوئری‌های صحیح GitHub Search API با تاریخ پویا."""
    since = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%d")
    return [
        f"vless in:name,description pushed:>{since}",
        f"vless in:readme pushed:>{since}",
        f"v2ray config in:name,description pushed:>{since}",
        f"xray config in:name,description pushed:>{since}",
        "vless language:json",
        "vless language:yaml",
        "free vless proxy in:name,description",
        "vless subscription in:name,description",
    ]


def search_repos(session, token, max_repos=100):
    headers = gh_headers(token)
    found = {}

    for q in build_queries():
        print(f"🔍 کوئری: {q}", file=sys.stderr)
        resp = request_with_retry(
            session,
            f"{GITHUB_API}/search/repositories",
            headers=headers,
            params={"q": q, "sort": "updated", "order": "desc", "per_page": 30},
        )
        if resp is None or not resp.ok:
            print(f"  ⚠️ ناموفق: {resp.status_code if resp else 'no response'}", file=sys.stderr)
            continue
        for repo in resp.json().get("items", []):
            found[repo["full_name"]] = repo
        print(f"  → جمع کل: {len(found)}", file=sys.stderr)
        if len(found) >= max_repos * 2:
            break

    repos = sorted(found.values(), key=lambda r: r.get("updated_at", ""), reverse=True)
    repos = [r for r in repos if r.get("stargazers_count", 0) >= 1 or r.get("forks_count", 0) >= 1]
    return repos[:max_repos]


def list_repo_files(session, repo, token):
    """لیست فایل‌ها با SHA آخرین کامیت."""
    headers = gh_headers(token)
    owner_repo = repo["full_name"]
    branch = repo.get("default_branch", "main")

    try:
        resp = request_with_retry(
            session,
            f"{GITHUB_API}/repos/{owner_repo}/commits/{branch}",
            headers=headers,
            max_retries=2,
        )
        if not resp or not resp.ok:
            return [], None
        sha = resp.json()["sha"]
    except Exception:
        return [], None

    try:
        resp = request_with_retry(
            session,
            f"{GITHUB_API}/repos/{owner_repo}/git/trees/{sha}?recursive=1",
            headers=headers,
            max_retries=2,
        )
        if not resp or not resp.ok:
            return [], sha
        tree = resp.json().get("tree", [])
    except Exception:
        return [], sha

    candidates = []
    for t in tree:
        if t["type"] != "blob" or t.get("size", 0) > MAX_FILE_SIZE:
            continue
        path = t["path"]
        priority = len(FILE_PRIORITY)
        for i, pat in enumerate(FILE_PRIORITY):
            if pat.search(path):
                priority = i
                break
        else:
            continue
        candidates.append({"path": path, "priority": priority, "size": t.get("size", 0)})

    candidates.sort(key=lambda x: (x["priority"], -x["size"]))
    return candidates, sha


def extract_from_repo(session, repo, token):
    owner_repo = repo["full_name"]
    files, sha = list_repo_files(session, repo, token)
    links = set()

    if not sha:
        return links

    for f in files[:20]:
        path = f["path"]
        raw_url = f"https://raw.githubusercontent.com/{owner_repo}/{sha}/{path}"
        try:
            resp = request_with_retry(
                session,
                raw_url,
                max_retries=2,
                timeout=15,
                headers={"User-Agent": "vless-collector"},
            )
            if not resp or not resp.ok:
                continue
            if len(resp.content) > MAX_FILE_SIZE:
                continue
            text = resp.text
            for m in VLESS_RE.finditer(text):
                clean = m.group(0).rstrip(".,;)}]")
                links.add(clean)
        except Exception as e:
            print(f"    ⚠️ {path}: {type(e).__name__}", file=sys.stderr)

    return links


def load_known_repos(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except Exception:
        return {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=500)
    ap.add_argument("--max-repos", type=int, default=100)
    ap.add_argument("--out", default="data/links.json")
    ap.add_argument("--known", default="data/known_repos.json")
    args = ap.parse_args()

    token = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN")
    session = requests.Session()

    print("🔍 جستجوی ریپوهای جدید...", file=sys.stderr)
    new_repos = search_repos(session, token, args.max_repos)
    print(f"📦 {len(new_repos)} ریپوی جدید پیدا شد", file=sys.stderr)

    # ادغام با ریپوهای موفق قبلی
    known = load_known_repos(args.known)
    repo_map = {r["full_name"]: r for r in new_repos}
    for name in known:
        if name not in repo_map:
            repo_map[name] = {"full_name": name, "default_branch": "main"}

    all_repos = list(repo_map.values())
    print(f"📚 مجموع {len(all_repos)} ریپو برای بررسی", file=sys.stderr)

    raw_links = []
    stats = {"repos_checked": 0, "repos_with_links": []}

    for i, repo in enumerate(all_repos, 1):
        if len(raw_links) >= args.limit * 3:
            print(f"  ⏸️ رسیدن به سقف خام ({args.limit * 3})، توقف", file=sys.stderr)
            break
        print(f"  [{i}/{len(all_repos)}] {repo['full_name']}", file=sys.stderr)
        try:
            links = extract_from_repo(session, repo, token)
        except Exception as e:
            print(f"    ❌ {type(e).__name__}: {e}", file=sys.stderr)
            links = set()
        if links:
            raw_links.extend(links)
            stats["repos_with_links"].append(repo["full_name"])
            print(f"    ✅ {len(links)} لینک (جمع خام: {len(raw_links)})", file=sys.stderr)
        stats["repos_checked"] += 1

    unique_links, dup_count = dedup_links(raw_links)
    print(f"\n🔁 {len(raw_links)} خام → {len(unique_links)} یکتا ({dup_count} تکراری حذف شد)",
          file=sys.stderr)

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(unique_links[:args.limit], f, indent=2, ensure_ascii=False)

    known_out = {name: {"last_seen": datetime.now(timezone.utc).isoformat()}
                 for name in stats["repos_with_links"]}
    os.makedirs(os.path.dirname(args.known) or ".", exist_ok=True)
    with open(args.known, "w") as f:
        json.dump(known_out, f, indent=2)

    print(f"\n📊 آمار:", file=sys.stderr)
    print(f"  ریپوهای بررسی‌شده: {stats['repos_checked']}", file=sys.stderr)
    print(f"  ریپوهای دارای لینک: {len(stats['repos_with_links'])}", file=sys.stderr)
    print(f"  لینک‌های یکتا: {len(unique_links)}", file=sys.stderr)
    print(f"  تکراری حذف‌شده: {dup_count}", file=sys.stderr)


if __name__ == "__main__":
    main()