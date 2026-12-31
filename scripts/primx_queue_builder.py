#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

SHARD_REGEX = re.compile(r"^apt-arm64(?:-(\d+))?$")
DEB_REGEX = re.compile(r"^([^_]+)_([^_]+)_([^_]+)\.deb$")


def github_api_get(url: str, token: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "primx-package-factory",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        link_header = resp.headers.get("Link", "")
        next_url = None
        for part in link_header.split(","):
            if 'rel="next"' in part:
                match = re.search(r"<([^>]+)>", part)
                if match:
                    next_url = match.group(1)
        return data, next_url


def github_api_paginate(url: str, token: str):
    items = []
    cur = url
    while cur:
        page, cur = github_api_get(cur, token)
        if isinstance(page, list):
            items.extend(page)
        else:
            break
    return items


def download_text(url: str, token: str) -> str:
    headers = {"User-Agent": "primx-package-factory"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read().decode("utf-8", errors="ignore")
    except urllib.error.URLError:
        return ""


def shard_number(tag: str) -> int:
    m = SHARD_REGEX.match(tag)
    if not m:
        return 9999
    return int(m.group(1)) if m.group(1) else 1


def normalize_pkg_name(name: str) -> str:
    return name.replace("+", "-")


def is_blacklisted_aarch64(build_sh_path: Path) -> bool:
    try:
        content = build_sh_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return True
    match = re.search(r'TERMUX_PKG_BLACKLISTED_ARCHES\s*=\s*"([^"]*)"', content)
    if match:
        arches = [a.strip() for a in match.group(1).replace(",", " ").split()]
        if "aarch64" in arches:
            return True
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--termux-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--start-letter", default="a")
    parser.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"[PLAN] Scanning releases for {args.repo}...")
    releases = github_api_paginate(
        f"https://api.github.com/repos/{args.repo}/releases?per_page=100",
        token,
    )

    built_map = {}
    shard_counts = {}
    latest_log_assets = {}

    for rel in releases:
        tag = rel.get("tag_name", "")
        rel_id = rel.get("id")
        if tag == "latest-log":
            assets = github_api_paginate(
                f"https://api.github.com/repos/{args.repo}/releases/{rel_id}/assets?per_page=100",
                token,
            )
            for asset in assets:
                latest_log_assets[asset["name"]] = asset["browser_download_url"]
            continue

        if not tag.startswith("apt-arm64"):
            continue

        assets = github_api_paginate(
            f"https://api.github.com/repos/{args.repo}/releases/{rel_id}/assets?per_page=100",
            token,
        )
        shard_counts[tag] = len(assets)

        for asset in assets:
            fname = asset["name"]
            m = DEB_REGEX.match(fname)
            if not m:
                continue
            pkg_key, version, arch = m.group(1), m.group(2), m.group(3)
            if arch not in ("aarch64", "all"):
                continue
            updated_at = asset.get("updated_at", "")
            existing = built_map.get(pkg_key)
            if (existing is None) or (updated_at >= existing["updated_at"]):
                built_map[pkg_key] = {
                    "filename": fname,
                    "version": version,
                    "arch": arch,
                    "release": tag,
                    "url": asset["browser_download_url"],
                    "updated_at": updated_at,
                }

    failed_set = set()
    if not args.retry_failed and "factory_failed.txt" in latest_log_assets:
        raw_failed = download_text(latest_log_assets["factory_failed.txt"], token)
        for line in raw_failed.splitlines():
            item = line.strip().split()[0] if line.strip() else ""
            if item and not item.startswith("#"):
                failed_set.add(item)

    packages_dir = Path(args.termux_dir) / "packages"
    if not packages_dir.is_dir():
        print(f"[ERROR] packages directory not found: {packages_dir}", file=sys.stderr)
        sys.exit(1)

    start_prefix = args.start_letter.strip().lower()[:1] or "a"
    all_termux_pkgs = []
    skipped_built = 0
    skipped_blacklisted = 0
    skipped_failed = 0
    skipped_letter = 0
    remaining_queue = []

    for pkg_dir in sorted(packages_dir.iterdir()):
        if not pkg_dir.is_dir():
            continue
        build_sh = pkg_dir / "build.sh"
        if not build_sh.is_file():
            continue

        pkg_name = pkg_dir.name
        all_termux_pkgs.append(pkg_name)

        if is_blacklisted_aarch64(build_sh):
            skipped_blacklisted += 1
            continue

        norm_name = normalize_pkg_name(pkg_name)
        if (pkg_name in built_map) or (norm_name in built_map):
            skipped_built += 1
            continue

        if pkg_name in failed_set:
            skipped_failed += 1
            continue

        if pkg_name.lower() < start_prefix:
            skipped_letter += 1
            continue

        remaining_queue.append(pkg_name)

    (out_dir / "built_map.json").write_text(
        json.dumps(built_map, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    (out_dir / "remaining_queue.json").write_text(
        json.dumps(remaining_queue, indent=2),
        encoding="utf-8",
    )
    (out_dir / "shard_counts.json").write_text(
        json.dumps(shard_counts, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    summary_lines = [
        "=== PrimX Remaining Factory Plan ===",
        f"Total Termux main packages  : {len(all_termux_pkgs)}",
        f"Already built (.deb keys)   : {len(built_map)}",
        f"Skipped (already built)     : {skipped_built}",
        f"Skipped (aarch64 blacklist) : {skipped_blacklisted}",
        f"Skipped (previous failed)   : {skipped_failed}",
        f"Skipped (< start_letter)    : {skipped_letter}",
        f"Remaining to build now      : {len(remaining_queue)}",
        "Active Shards:",
    ]
    for tag in sorted(shard_counts.keys(), key=lambda t: (shard_number(t), t)):
        summary_lines.append(f"  - {tag}: {shard_counts[tag]} assets")
    if remaining_queue:
        summary_lines.append(f"First 10 in queue: {', '.join(remaining_queue[:10])}")
        summary_lines.append(f"Last 5 in queue  : {', '.join(remaining_queue[-5:])}")

    summary_text = "\n".join(summary_lines) + "\n"
    (out_dir / "plan_summary.txt").write_text(summary_text, encoding="utf-8")


if __name__ == "__main__":
    main()
