
#!/usr/bin/env python3
"""جست‌وجوی GitHub، انتخاب جدیدترین مخازن و استخراج لینک‌های VLESS."""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

from common import clean_link, dedup_links, request_with_retry

GITHUB_API = "https://api.github.com"
MAX_FILE_SIZE = 2 * 1024 * 1024

VLESS_RE = re.compile(
    r"vless://[^@\s/?#<>\"']+@[^:@\s/?#<>\"']+:\d+"
    r"(?:\?[^#\s<>\"']*)?(?:#[^\s<>\"']*)?",
    re.IGNORECASE,
)

FILE_PRIORITY = [
    re.compile(
        r"(^|/)(config|vless|subscription|sub|nodes?|proxies|all)"
        r"\.(txt|json|yaml|yml|conf|list)$", re.I
    ),
    re.compile(r"(^|/)(config|vless|sub|all)", re.I),
    re.compile(r"\.(txt|json|yaml|yml|conf|list|sub)$", re.I),
    re.compile(r"README\.md$", re.I),
]


def gh_headers(token):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "vless-collector",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def build_queries():
    since = (
        datetime.now(timezone.utc) - timedelta(days=30)
    ).strftime("%Y-%m-%d")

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


def search_repos(session, token, max_repos):
    """جمع‌آوری نتایج تمام جست‌وجوها و انتخاب جدیدترین مخازن."""

    found = {}
    headers = gh_headers(token)

    # تمام Queryها اجرا می‌شوند تا نتایج Queryهای بعدی
    # نیز فرصت ورود به رتبه‌بندی نهایی را داشته باشند.
    for query in build_queries():
        print(f"🔎 {query}", file=sys.stderr)

        resp = request_with_retry(
            session,
            f"{GITHUB_API}/search/repositories",
            headers=headers,
            params={
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": 100,
            },
            max_retries=4,
        )

        if resp is None or not resp.ok:
            print(
                f"⚠️ جست‌وجو ناموفق: "
                f"{resp.status_code if resp is not None else 'no response'}",
                file=sys.stderr,
            )
            continue

        try:
            items = resp.json().get("items", [])
        except (ValueError, AttributeError):
            print("⚠️ پاسخ نامعتبر GitHub", file=sys.stderr)
            continue

        for repo in items:
            name = repo.get("full_name")
            if not name:
                continue

            previous = found.get(name)

            # اگر مخزن در چند Query پیدا شد،
            # اطلاعات جدیدتر آن حفظ شود.
            if previous is None:
                found[name] = repo
            else:
                old_date = previous.get("updated_at", "")
                new_date = repo.get("updated_at", "")
                if new_date > old_date:
                    found[name] = repo

        resp.close()

    # حذف مخازن بدون فعالیت قابل‌توجه
    repos = [
        repo for repo in found.values()
        if (
            repo.get("stargazers_count", 0) >= 1
            or repo.get("forks_count", 0) >= 1
        )
    ]

    # مرتب‌سازی بر اساس آخرین به‌روزرسانی
    repos.sort(
        key=lambda repo: repo.get("updated_at") or "",
        reverse=True,
    )

    selected = repos[:max_repos]

    print(
        f"📊 مخازن پیدا‌شده: {len(found)} | "
        f"پس از فیلتر: {len(repos)} | "
        f"انتخاب نهایی: {len(selected)}",
        file=sys.stderr,
    )

    if selected:
        print(
            f"🆕 جدیدترین مخزن: {selected[0]['full_name']} "
            f"| {selected[0].get('updated_at')}",
            file=sys.stderr,
        )
        print(
            f"📅 قدیمی‌ترین مخزن انتخاب‌شده: "
            f"{selected[-1]['full_name']} "
            f"| {selected[-1].get('updated_at')}",
            file=sys.stderr,
        )

    return selected


def load_known(path):
    if not os.path.exists(path):
        return {}

    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def get_repo_metadata(session, name, token):
    resp = request_with_retry(
        session,
        f"{GITHUB_API}/repos/{name}",
        headers=gh_headers(token),
        max_retries=3,
    )

    if resp is not None and resp.ok:
        data = resp.json()
        return {
            "full_name": data["full_name"],
            "default_branch": data.get("default_branch", "main"),
            "updated_at": data.get("updated_at", ""),
        }

    return None


def list_repo_files(session, repo, token, max_files):
    owner_repo = repo["full_name"]
    branch = repo.get("default_branch") or "main"
    headers = gh_headers(token)

    commit = request_with_retry(
        session,
        f"{GITHUB_API}/repos/{owner_repo}/commits/"
        f"{quote(branch, safe='')}",
        headers=headers,
        max_retries=3,
    )

    if commit is None or not commit.ok:
        return [], None

    sha = commit.json().get("sha")
    if not sha:
        return [], None

    tree_resp = request_with_retry(
        session,
        f"{GITHUB_API}/repos/{owner_repo}/git/trees/{sha}",
        headers=headers,
        params={"recursive": "1"},
        max_retries=3,
    )

    if tree_resp is None or not tree_resp.ok:
        return [], sha

    payload = tree_resp.json()

    if payload.get("truncated"):
        print(
            f"⚠️ درخت {owner_repo} ناقص است؛ "
            "فایل‌های دریافت‌شده بررسی می‌شوند",
            file=sys.stderr,
        )

    candidates = []

    for item in payload.get("tree", []):
        if item.get("type") != "blob":
            continue

        if item.get("size", 0) > MAX_FILE_SIZE:
            continue

        path = item.get("path", "")

        priority = next(
            (
                i for i, pattern in enumerate(FILE_PRIORITY)
                if pattern.search(path)
            ),
            None,
        )

        if priority is not None:
            candidates.append({
                "path": path,
                "priority": priority,
                "size": item.get("size", 0),
            })

    candidates.sort(
        key=lambda item: (
            item["priority"],
            -item["size"],
            item["path"].lower(),
        )
    )

    return candidates[:max_files], sha


def extract_from_repo(session, repo, token, max_files):
    owner_repo = repo["full_name"]

    files, sha = list_repo_files(
        session, repo, token, max_files
    )

    links = []

    if not sha:
        return links

    for item in files:
        path = item["path"]

        raw_url = (
            f"https://raw.githubusercontent.com/"
            f"{owner_repo}/{sha}/{quote(path, safe='/')}"
        )

        resp = request_with_retry(
            session,
            raw_url,
            timeout=20,
            max_retries=3,
            headers={"User-Agent": "vless-collector"},
        )

        if resp is None:
            continue

        if not resp.ok:
            resp.close()
            continue

        if len(resp.content) > MAX_FILE_SIZE:
            resp.close()
            continue

        content = resp.content
        encoding = resp.encoding or "utf-8"
        resp.close()

        text = content.decode(encoding, errors="replace")

        for match in VLESS_RE.finditer(text):
            candidate = clean_link(match.group(0))
            if candidate:
                links.append(candidate)

    return links


def main():
    ap = argparse.ArgumentParser()

    ap.add_argument("--limit", type=int, default=500)
    ap.add_argument("--max-repos", type=int, default=100)
    ap.add_argument("--max-files-per-repo", type=int, default=40)
    ap.add_argument("--out", default="data/links.json")
    ap.add_argument("--known", default="data/known_repos.json")

    args = ap.parse_args()

    if min(
        args.limit,
        args.max_repos,
        args.max_files_per_repo,
    ) < 1:
        ap.error(
            "limit، max-repos و max-files-per-repo باید مثبت باشند"
        )

    token = (
        os.environ.get("GH_PAT")
        or os.environ.get("GITHUB_TOKEN")
    )

    session = requests.Session()
    session.headers.update({
        "Accept": "application/vnd.github+json",
        "User-Agent": "vless-collector",
    })

    known = load_known(args.known)

    print(
        "🔍 جست‌وجوی مخازن GitHub و انتخاب جدیدترین‌ها...",
        file=sys.stderr,
    )

    # فقط نتایج جست‌وجوی فعلی انتخاب می‌شوند.
    # known_repos دیگر به فهرست مخازن اضافه نمی‌شود.
    repos = search_repos(
        session,
        token,
        args.max_repos,
    )

    raw_links = []
    updated_known = dict(known)

    for index, repo in enumerate(repos, 1):
        name = repo["full_name"]

        print(
            f"[{index}/{len(repos)}] {name} "
            f"| Updated: {repo.get('updated_at', 'unknown')}",
            file=sys.stderr,
        )

        previous = (
            known.get(name, {})
            if isinstance(known.get(name), dict)
            else {}
        )

        try:
            links = extract_from_repo(
                session,
                repo,
                token,
                args.max_files_per_repo,
            )
        except Exception as exc:
            print(
                f"  ⚠️ {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            links = []

        now = datetime.now(timezone.utc).isoformat()

        # تاریخچه برای مخازن بررسی‌شده حفظ می‌شود،
        # اما این تاریخچه در انتخاب مخازن نقشی ندارد.
        updated_known[name] = {
            "default_branch": repo.get("default_branch", "main"),
            "updated_at": repo.get("updated_at", ""),
            "last_checked": now,
            "last_seen": now,
            "last_link_count": len(links),
            "first_seen": previous.get("first_seen", now),
        }

        if links:
            raw_links.extend(links)
            print(f"  ✅ {len(links)} لینک", file=sys.stderr)
        else:
            print("  ⚠️ لینک VLESS پیدا نشد", file=sys.stderr)

        # جلوگیری از دانلود و پردازش غیرضروری
        if len(raw_links) >= args.limit * 5:
            print(
                "⏸️ سقف استخراج خام رسید؛ ادامه متوقف شد",
                file=sys.stderr,
            )
            break

    unique, duplicates = dedup_links(raw_links)

    os.makedirs(
        os.path.dirname(args.out) or ".",
        exist_ok=True,
    )
    os.makedirs(
        os.path.dirname(args.known) or ".",
        exist_ok=True,
    )

    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(
            unique[:args.limit],
            f,
            indent=2,
            ensure_ascii=False,
        )

    with open(args.known, "w", encoding="utf-8") as f:
        json.dump(
            updated_known,
            f,
            indent=2,
            ensure_ascii=False,
            sort_keys=True,
        )

    print(
        f"📊 مخازن انتخاب‌شده: {len(repos)}",
        file=sys.stderr,
    )
    print(
        f"🔗 لینک خام: {len(raw_links)} | "
        f"یکتا: {len(unique)} | "
        f"تکراری حذف‌شده: {duplicates}",
        file=sys.stderr,
    )
    print(
        f"💾 لینک ذخیره‌شده: {min(len(unique), args.limit)}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(
            f"خطای collect: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        raise SystemExit(1)
