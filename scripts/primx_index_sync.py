#!/usr/bin/env python3
import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

SHARD_REGEX = re.compile(r"^apt-arm64(?:-(\d+))?$")
DEB_REGEX = re.compile(r"^([^_]+)_([^_]+)_([^_]+)\.deb$")


def github_api_get(url: str, token: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "primx-index-sync",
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


def shard_number(tag: str) -> int:
    m = SHARD_REGEX.match(tag)
    if not m:
        return 9999
    return int(m.group(1)) if m.group(1) else 1


def download_bytes(url: str, token: str) -> bytes:
    headers = {"User-Agent": "primx-index-sync"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                return resp.read()
        except Exception:
            time.sleep(2 * (attempt + 1))
    return b""


def download_to_file(url: str, dest: Path, token: str) -> bool:
    headers = {"User-Agent": "primx-index-sync"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=180) as resp, open(dest, "wb") as f:
                shutil.copyfileobj(resp, f)
            return True
        except Exception:
            time.sleep(2 * (attempt + 1))
    return False


def compute_hashes(file_path: Path):
    md5 = hashlib.md5()
    sha1 = hashlib.sha1()
    sha256 = hashlib.sha256()
    size = 0
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            md5.update(chunk)
            sha1.update(chunk)
            sha256.update(chunk)
    return size, md5.hexdigest(), sha1.hexdigest(), sha256.hexdigest()


def build_deb_stanza(deb_path: Path, asset_name: str) -> str:
    res = subprocess.run(
        ["dpkg-deb", "-f", str(deb_path)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    control_lines = [line for line in res.stdout.splitlines() if line.strip()]
    size, md5_h, sha1_h, sha256_h = compute_hashes(deb_path)
    control_lines.append(f"Filename: {asset_name}")
    control_lines.append(f"Size: {size}")
    control_lines.append(f"MD5sum: {md5_h}")
    control_lines.append(f"SHA1: {sha1_h}")
    control_lines.append(f"SHA256: {sha256_h}")
    return "\n".join(control_lines) + "\n"


def generate_release_file(shard_tag: str, packages_path: Path, packages_gz_path: Path) -> str:
    p_size, p_md5, p_sha1, p_sha256 = compute_hashes(packages_path)
    gz_size, gz_md5, gz_sha1, gz_sha256 = compute_hashes(packages_gz_path)
    now_str = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S UTC")
    return (
        f"Origin: PrimX\n"
        f"Label: PrimX-{shard_tag}\n"
        f"Suite: stable\n"
        f"Codename: primx\n"
        f"Date: {now_str}\n"
        f"Architectures: aarch64 all\n"
        f"Components: main\n"
        f"Description: PrimX-IDE Native Termux APT Repository ({shard_tag})\n"
        f"MD5Sum:\n"
        f" {p_md5} {p_size:16d} Packages\n"
        f" {gz_md5} {gz_size:16d} Packages.gz\n"
        f"SHA1:\n"
        f" {p_sha1} {p_size:16d} Packages\n"
        f" {gz_sha1} {gz_size:16d} Packages.gz\n"
        f"SHA256:\n"
        f" {p_sha256} {p_size:16d} Packages\n"
        f" {gz_sha256} {gz_size:16d} Packages.gz\n"
    )


def upload_assets(repo: str, tag: str, files):
    cmd = ["gh", "release", "upload", tag, "--repo", repo, "--clobber"] + [str(f) for f in files]
    subprocess.run(cmd, check=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--plan-dir", required=True)
    parser.add_argument("--workers-dir", required=True)
    parser.add_argument("--force-reindex-all", action="store_true")
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    work_tmp = Path("/tmp/primx-index-work")
    work_tmp.mkdir(parents=True, exist_ok=True)

    releases = github_api_paginate(
        f"https://api.github.com/repos/{args.repo}/releases?per_page=100",
        token,
    )

    shard_releases = {}
    latest_log_assets = {}
    has_latest_log = False

    for rel in releases:
        tag = rel.get("tag_name", "")
        rel_id = rel["id"]
        if tag == "latest-log":
            has_latest_log = True
            assets = github_api_paginate(
                f"https://api.github.com/repos/{args.repo}/releases/{rel_id}/assets?per_page=100",
                token,
            )
            for asset in assets:
                latest_log_assets[asset["name"]] = asset["browser_download_url"]
        elif tag.startswith("apt-arm64"):
            shard_releases[tag] = rel_id

    if not has_latest_log:
        subprocess.run(
            [
                "gh",
                "release",
                "create",
                "latest-log",
                "--repo",
                args.repo,
                "--title",
                "PrimX Factory Logs",
                "--notes",
                "Live build logs and APT index cache.",
            ],
            check=False,
        )

    done_set = set()
    failed_map = {}

    if "factory_done.txt" in latest_log_assets:
        raw = download_bytes(latest_log_assets["factory_done.txt"], token).decode("utf-8", errors="ignore")
        for line in raw.splitlines():
            p = line.strip()
            if p:
                done_set.add(p)

    if "factory_failed.txt" in latest_log_assets:
        raw = download_bytes(latest_log_assets["factory_failed.txt"], token).decode("utf-8", errors="ignore")
        for line in raw.splitlines():
            s = line.strip()
            if s:
                key = s.split()[0]
                failed_map[key] = s

    modified_shards = set()
    workers_dir = Path(args.workers_dir)
    if workers_dir.is_dir():
        for done_file in workers_dir.rglob("worker_*_done.txt"):
            for line in done_file.read_text(encoding="utf-8").splitlines():
                p = line.strip()
                if p:
                    done_set.add(p)
                    failed_map.pop(p, None)
        for fail_file in workers_dir.rglob("worker_*_failed.txt"):
            for line in fail_file.read_text(encoding="utf-8").splitlines():
                s = line.strip()
                if s:
                    key = s.split()[0]
                    if key not in done_set:
                        failed_map[key] = s
        for shard_file in workers_dir.rglob("worker_*_shards.json"):
            for tag in json.loads(shard_file.read_text(encoding="utf-8")):
                modified_shards.add(tag)

    deb_cache = {}
    if "deb_index_cache.json" in latest_log_assets:
        raw_cache = download_bytes(latest_log_assets["deb_index_cache.json"], token)
        if raw_cache:
            try:
                deb_cache = json.loads(raw_cache.decode("utf-8"))
            except json.JSONDecodeError:
                deb_cache = {}

    target_shards = sorted(shard_releases.keys(), key=lambda t: (shard_number(t), t))
    reindexed_shards = []
    total_debs_across_shards = 0
    shard_summary_lines = []

    for tag in target_shards:
        rel_id = shard_releases[tag]
        assets = github_api_paginate(
            f"https://api.github.com/repos/{args.repo}/releases/{rel_id}/assets?per_page=100",
            token,
        )
        asset_names = {a["name"] for a in assets}
        deb_assets = [a for a in assets if DEB_REGEX.match(a["name"])]
        total_debs_across_shards += len(deb_assets)
        shard_summary_lines.append(f"  - {tag}: {len(deb_assets)} .deb files ({len(assets)} total assets)")

        missing_index = ("Packages.gz" not in asset_names) or ("Release" not in asset_names)
        if not args.force_reindex_all and (tag not in modified_shards) and not missing_index:
            continue

        reindexed_shards.append(tag)
        print(f"[INDEX] Building Packages/Release index for {tag} ({len(deb_assets)} debs)...", flush=True)

        latest_per_pkg = {}
        for asset in deb_assets:
            m = DEB_REGEX.match(asset["name"])
            if not m:
                continue
            pkg_key = m.group(1)
            prev = latest_per_pkg.get(pkg_key)
            if (prev is None) or (asset.get("updated_at", "") >= prev.get("updated_at", "")):
                latest_per_pkg[pkg_key] = asset

        stanzas = []
        for pkg_key in sorted(latest_per_pkg.keys()):
            asset = latest_per_pkg[pkg_key]
            cache_key = f"{tag}/{asset['name']}@{asset.get('size', 0)}"
            stanza = deb_cache.get(cache_key)
            if not stanza:
                tmp_deb = work_tmp / asset["name"]
                if download_to_file(asset["browser_download_url"], tmp_deb, token):
                    try:
                        stanza = build_deb_stanza(tmp_deb, asset["name"])
                        deb_cache[cache_key] = stanza
                    except Exception as exc:
                        print(f"[INDEX WARN] Failed dpkg-deb on {asset['name']}: {exc}", flush=True)
                    finally:
                        try:
                            tmp_deb.unlink()
                        except OSError:
                            pass
            if stanza:
                stanzas.append(stanza)

        shard_dir = work_tmp / tag
        shard_dir.mkdir(parents=True, exist_ok=True)
        packages_path = shard_dir / "Packages"
        packages_gz_path = shard_dir / "Packages.gz"
        release_path = shard_dir / "Release"

        packages_content = "\n".join(stanzas) + ("\n" if stanzas else "")
        packages_path.write_text(packages_content, encoding="utf-8")
        with gzip.open(packages_gz_path, "wb") as gz_f:
            gz_f.write(packages_content.encode("utf-8"))

        release_text = generate_release_file(tag, packages_path, packages_gz_path)
        release_path.write_text(release_text, encoding="utf-8")

        upload_assets(args.repo, tag, [packages_path, packages_gz_path, release_path])
        print(f"[INDEX] Uploaded Packages, Packages.gz, Release -> {tag}", flush=True)

    log_dir = work_tmp / "latest-log"
    log_dir.mkdir(parents=True, exist_ok=True)

    done_path = log_dir / "factory_done.txt"
    failed_path = log_dir / "factory_failed.txt"
    cache_path = log_dir / "deb_index_cache.json"
    status_path = log_dir / "primx_remaining_status.txt"
    sources_path = log_dir / "primx_sources.list"

    done_path.write_text("\n".join(sorted(done_set)) + ("\n" if done_set else ""), encoding="utf-8")
    failed_path.write_text(
        "\n".join(failed_map[k] for k in sorted(failed_map.keys())) + ("\n" if failed_map else ""),
        encoding="utf-8",
    )
    cache_path.write_text(json.dumps(deb_cache, sort_keys=True), encoding="utf-8")

    sources_lines = [
        "# Auto-generated PrimX APT sources.list",
        "# Copy to: /data/data/com.primx/files/usr/etc/apt/sources.list",
    ]
    for tag in target_shards:
        sources_lines.append(
            f"deb [trusted=yes] https://github.com/{args.repo}/releases/download/{tag} ./"
        )
    sources_path.write_text("\n".join(sources_lines) + "\n", encoding="utf-8")

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    status_lines = [
        "=== PrimX Remaining Packages Factory Status ===",
        f"Updated UTC          : {now_iso}",
        f"Total .deb in shards : {total_debs_across_shards}",
        f"Total Done logged    : {len(done_set)}",
        f"Total Failed logged  : {len(failed_map)}",
        f"Shards re-indexed    : {', '.join(reindexed_shards) if reindexed_shards else 'none'}",
        "Shards Overview:",
    ] + shard_summary_lines
    status_path.write_text("\n".join(status_lines) + "\n", encoding="utf-8")

    upload_assets(
        args.repo,
        "latest-log",
        [done_path, failed_path, status_path, sources_path, cache_path],
    )
    print(status_path.read_text(encoding="utf-8"), flush=True)


if __name__ == "__main__":
    main()
