#!/usr/bin/env python3
import argparse
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

SHARD_REGEX = re.compile(r"^apt-arm64(?:-(\d+))?$")
SHARD_ASSET_LIMIT = 850
PER_PKG_TIMEOUT_SEC = 12600  # 3.5 hours max for heavy compilers (rust/swift/zig)


def run_cmd(cmd, cwd=None, timeout=None, check=False, capture=False):
    return subprocess.run(
        cmd,
        cwd=cwd,
        timeout=timeout,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )


def github_api_get(url: str, token: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "primx-package-worker",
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
        return -1
    return int(m.group(1)) if m.group(1) else 1


def shard_tag_for_num(num: int) -> str:
    return "apt-arm64" if num == 1 else f"apt-arm64-{num}"


def find_or_create_active_shard(repo: str, token: str) -> str:
    releases = github_api_paginate(
        f"https://api.github.com/repos/{repo}/releases?per_page=100",
        token,
    )
    shards = []
    for rel in releases:
        tag = rel.get("tag_name", "")
        num = shard_number(tag)
        if num > 0:
            shards.append((num, tag, rel["id"]))

    shards.sort(key=lambda x: x[0])
    for num, tag, rel_id in shards:
        if num == 1:
            continue
        assets = github_api_paginate(
            f"https://api.github.com/repos/{repo}/releases/{rel_id}/assets?per_page=100",
            token,
        )
        if len(assets) < SHARD_ASSET_LIMIT:
            return tag

    next_num = (shards[-1][0] + 1) if shards else 2
    if next_num < 2:
        next_num = 2
    next_tag = shard_tag_for_num(next_num)
    print(f"[SHARD] Creating new shard release: {next_tag}", flush=True)
    run_cmd(
        [
            "gh",
            "release",
            "create",
            next_tag,
            "--repo",
            repo,
            "--title",
            f"PrimX APT ARM64 Shard {next_num}",
            "--notes",
            f"Auto-created sharded APT bucket {next_tag} for com.primx (aarch64).",
        ],
        check=False,
    )
    return next_tag


def patch_termux_for_primx(termux_dir: Path):
    props_file = termux_dir / "scripts" / "properties.sh"
    text = props_file.read_text(encoding="utf-8")
    text = re.sub(
        r'(TERMUX_APP_+PACKAGE(?:_NAME)?[^\n]*?)com\.termux',
        r'\1com.primx',
        text,
    )
    text = text.replace("/data/data/com.termux", "/data/data/com.primx")
    props_file.write_text(text, encoding="utf-8")
    matched = [ln.strip() for ln in text.splitlines() if "com.primx" in ln]
    print(f"[SETUP] Patched scripts/properties.sh ({len(matched)} com.primx lines).", flush=True)


def init_docker_env(termux_dir: Path):
    # Try direct creation as builder user (zero sudo-rs dependency)
    builder_init = (
        "mkdir -p /data/data/com.primx/files/usr /data/data/com.primx/files/home "
        "/data/data/.built-packages /home/builder/primx-preload"
    )
    res = run_cmd(
        ["./scripts/run-docker.sh", "bash", "-c", builder_init],
        cwd=str(termux_dir),
        check=False,
    )
    if res.returncode == 0:
        print("[SETUP] Initialized /data/data/com.primx as builder user (no sudo).", flush=True)
        return

    # Fallback: host-side docker exec -u 0 (bypasses container sudo-rs completely)
    print("[SETUP] Builder mkdir needs root ownership; falling back to docker exec -u 0...", flush=True)
    cid_res = run_cmd(
        ["docker", "ps", "-q", "--filter", "name=termux-package-builder"],
        capture=True,
        check=False,
    )
    cid = (cid_res.stdout or "").strip().splitlines()[0] if (cid_res.stdout or "").strip() else ""
    if not cid:
        cid_res = run_cmd(["docker", "ps", "-lq"], capture=True, check=False)
        cid = (cid_res.stdout or "").strip().splitlines()[0] if (cid_res.stdout or "").strip() else ""
    if not cid:
        raise RuntimeError(f"Docker container init failed (code {res.returncode}) and no container found")

    root_init = (
        "mkdir -p /data/data/com.primx/files/usr /data/data/com.primx/files/home "
        "/data/data/.built-packages /home/builder/primx-preload && "
        "chown -R builder:builder /data /home/builder/primx-preload"
    )
    res2 = run_cmd(
        ["docker", "exec", "-u", "0", cid, "bash", "-c", root_init],
        cwd=str(termux_dir),
        check=False,
    )
    if res2.returncode != 0:
        raise RuntimeError(f"Docker root dir setup failed with code {res2.returncode}")
    print(f"[SETUP] Initialized /data/data/com.primx via docker exec -u 0 ({cid}).", flush=True)


def get_pkg_and_subpkg_names(termux_dir: Path, pkg_name: str):
    pkg_dir = termux_dir / "packages" / pkg_name
    names = [pkg_name]
    if pkg_dir.is_dir():
        for sub in pkg_dir.glob("*.subpackage.sh"):
            sub_name = sub.name.replace(".subpackage.sh", "")
            if sub_name not in names:
                names.append(sub_name)
    return names


def download_file(url: str, dest: Path, token: str) -> bool:
    headers = {"User-Agent": "primx-package-worker"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp, open(dest, "wb") as f:
                shutil.copyfileobj(resp, f)
            return True
        except Exception as exc:
            print(f"[WARN] Download attempt {attempt + 1} failed for {url}: {exc}", flush=True)
            time.sleep(2 * (attempt + 1))
    return False


def preload_dependencies(
    termux_dir: Path,
    pkg_name: str,
    built_map: dict,
    preloaded_set: set,
    token: str,
):
    try:
        res = run_cmd(
            ["python3", "scripts/build-order.py", f"packages/{pkg_name}"],
            cwd=str(termux_dir),
            timeout=120,
            capture=True,
        )
        if res.returncode != 0:
            return
    except Exception:
        return

    deps = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if line.startswith("packages/"):
            dep_name = line.split("/", 1)[1].strip("/")
            if dep_name != pkg_name:
                deps.append(dep_name)

    preload_host_dir = termux_dir / "primx_preload_cache"
    preload_host_dir.mkdir(exist_ok=True)

    for dep in deps:
        if dep in preloaded_set:
            continue

        candidate_debs = get_pkg_and_subpkg_names(termux_dir, dep)
        matched_entries = []
        for cand in candidate_debs:
            entry = built_map.get(cand) or built_map.get(cand.replace("+", "-"))
            if entry:
                matched_entries.append((cand, entry))

        if not matched_entries:
            continue

        extracted_any = False
        for _, entry in matched_entries:
            local_deb = preload_host_dir / entry["filename"]
            if not local_deb.is_file():
                if not download_file(entry["url"], local_deb, token):
                    continue
            container_deb = f"/home/builder/termux-packages/primx_preload_cache/{entry['filename']}"
            ex = run_cmd(
                [
                    "./scripts/run-docker.sh",
                    "bash",
                    "-c",
                    f'dpkg-deb -x "{container_deb}" /',
                ],
                cwd=str(termux_dir),
                timeout=180,
                capture=True,
            )
            if ex.returncode == 0:
                extracted_any = True
            try:
                local_deb.unlink()
            except OSError:
                pass

        if extracted_any:
            mark_cmd = (
                "set -e; "
                "source ./scripts/properties.sh; "
                "TERMUX_PKG_REVISION=0; "
                "TERMUX_PKG_EPOCH=''; "
                f"source ./packages/{dep}/build.sh; "
                'FULLVER="$TERMUX_PKG_VERSION"; '
                'if [ "$TERMUX_PKG_REVISION" != "0" ] || [ "$FULLVER" != "${FULLVER/-/}" ]; then '
                '  FULLVER="${FULLVER}-${TERMUX_PKG_REVISION}"; '
                "fi; "
                'if [ -n "$TERMUX_PKG_EPOCH" ]; then '
                '  FULLVER="${TERMUX_PKG_EPOCH}:${FULLVER}"; '
                "fi; "
                f'echo "$FULLVER" > "/data/data/.built-packages/{dep}"'
            )
            run_cmd(
                ["./scripts/run-docker.sh", "bash", "-c", mark_cmd],
                cwd=str(termux_dir),
                timeout=60,
                capture=True,
            )
            preloaded_set.add(dep)
            print(f"[PRELOAD] Injected prebuilt com.primx dep: {dep}", flush=True)


def upload_deb_to_shard(repo: str, token: str, deb_path: Path, current_shard: str):
    shard = current_shard
    for attempt in range(4):
        res = run_cmd(
            [
                "gh",
                "release",
                "upload",
                shard,
                str(deb_path),
                "--repo",
                repo,
                "--clobber",
            ],
            timeout=300,
            capture=True,
        )
        if res.returncode == 0:
            return True, shard

        err_msg = (res.stderr or "") + (res.stdout or "")
        print(f"[UPLOAD WARN] {deb_path.name} -> {shard} attempt {attempt + 1}: {err_msg.strip()}", flush=True)
        if "422" in err_msg or "more than" in err_msg.lower() or "limit" in err_msg.lower():
            shard = find_or_create_active_shard(repo, token)
        else:
            time.sleep(5 * (attempt + 1))

    return False, shard


def cleanup_pkg_build_cache(termux_dir: Path, pkg_name: str):
    clean_cmd = (
        f'rm -rf "/home/builder/.termux-build/{pkg_name}/build" '
        f'"/home/builder/.termux-build/{pkg_name}/src" '
        f'"/home/builder/.termux-build/{pkg_name}/tmp" '
        f'"/home/builder/.termux-build/{pkg_name}/massage"'
    )
    run_cmd(
        ["./scripts/run-docker.sh", "bash", "-c", clean_cmd],
        cwd=str(termux_dir),
        timeout=120,
        capture=True,
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--termux-dir", required=True)
    parser.add_argument("--plan-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--worker-id", type=int, required=True)
    parser.add_argument("--worker-count", type=int, required=True)
    parser.add_argument("--max-hours", type=float, default=4.5)
    args = parser.parse_args()

    token = os.environ.get("GITHUB_TOKEN", "")
    termux_dir = Path(args.termux_dir)
    plan_dir = Path(args.plan_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    queue = json.loads((plan_dir / "remaining_queue.json").read_text(encoding="utf-8"))
    built_map = json.loads((plan_dir / "built_map.json").read_text(encoding="utf-8"))

    my_pkgs = [pkg for idx, pkg in enumerate(queue) if idx % args.worker_count == args.worker_id]
    print(
        f"[WORKER {args.worker_id}] Assigned {len(my_pkgs)} / {len(queue)} packages. "
        f"Soft timeout: {args.max_hours}h",
        flush=True,
    )

    done_list = []
    failed_list = []
    modified_shards = set()
    uploaded_count = 0

    def flush_logs():
        (out_dir / f"worker_{args.worker_id}_done.txt").write_text(
            "\n".join(done_list) + ("\n" if done_list else ""),
            encoding="utf-8",
        )
        (out_dir / f"worker_{args.worker_id}_failed.txt").write_text(
            "\n".join(failed_list) + ("\n" if failed_list else ""),
            encoding="utf-8",
        )
        (out_dir / f"worker_{args.worker_id}_shards.json").write_text(
            json.dumps(sorted(modified_shards), indent=2),
            encoding="utf-8",
        )

    flush_logs()
    if not my_pkgs:
        return

    patch_termux_for_primx(termux_dir)
    init_docker_env(termux_dir)

    output_dir = termux_dir / "output"
    output_dir.mkdir(exist_ok=True)

    active_shard = find_or_create_active_shard(args.repo, token)
    print(f"[WORKER {args.worker_id}] Initial active shard: {active_shard}", flush=True)

    preloaded_set = set()
    start_ts = time.time()
    max_sec = int(args.max_hours * 3600)
    uploads_since_shard_check = 0

    for idx, pkg in enumerate(my_pkgs, start=1):
        elapsed = time.time() - start_ts
        if elapsed >= max_sec:
            print(
                f"[WORKER {args.worker_id}] Soft timeout reached ({elapsed / 3600:.2f}h). "
                "Stopping cleanly for next run.",
                flush=True,
            )
            break

        print(f"\n[WORKER {args.worker_id}] ({idx}/{len(my_pkgs)}) Building: {pkg}", flush=True)

        for old_deb in output_dir.glob("*.deb"):
            try:
                old_deb.unlink()
            except OSError:
                pass

        preload_dependencies(termux_dir, pkg, built_map, preloaded_set, token)

        try:
            res = run_cmd(
                [
                    "./scripts/run-docker.sh",
                    "./build-package.sh",
                    "-a",
                    "aarch64",
                    "-o",
                    "/home/builder/termux-packages/output",
                    pkg,
                ],
                cwd=str(termux_dir),
                timeout=PER_PKG_TIMEOUT_SEC,
                check=False,
            )
            build_ok = res.returncode == 0
        except subprocess.TimeoutExpired:
            print(f"[TIMEOUT] {pkg} exceeded {PER_PKG_TIMEOUT_SEC}s.", flush=True)
            build_ok = False

        produced_debs = sorted(output_dir.glob("*.deb"))
        if build_ok and produced_debs:
            all_uploaded = True
            for deb in produced_debs:
                if uploads_since_shard_check >= 15:
                    active_shard = find_or_create_active_shard(args.repo, token)
                    uploads_since_shard_check = 0

                ok, active_shard = upload_deb_to_shard(args.repo, token, deb, active_shard)
                if ok:
                    modified_shards.add(active_shard)
                    uploaded_count += 1
                    uploads_since_shard_check += 1
                    print(f"[UPLOADED] {deb.name} -> {active_shard}", flush=True)
                else:
                    all_uploaded = False

                try:
                    deb.unlink()
                except OSError:
                    pass

            if all_uploaded:
                done_list.append(pkg)
            else:
                failed_list.append(f"{pkg} # upload_failed")
        else:
            failed_list.append(f"{pkg} # build_failed")
            print(f"[FAILED] {pkg}", flush=True)

        cleanup_pkg_build_cache(termux_dir, pkg)
        flush_logs()

    flush_logs()
    print(
        f"[WORKER {args.worker_id}] Finished. Done: {len(done_list)}, "
        f"Failed: {len(failed_list)}, Uploaded DEBs: {uploaded_count}",
        flush=True,
    )


if __name__ == "__main__":
    main()
