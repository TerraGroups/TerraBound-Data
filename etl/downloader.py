#!/usr/bin/env python3
"""Verified, staged downloads. A completed chunk is bound to a remote version and digest."""
import argparse
import bz2
import hashlib
import json
import os
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
import requests

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")

def load_config(path):
    with open(path, encoding="utf-8") as source:
        return json.load(source)

def calculate_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for data in iter(lambda: source.read(4 * 1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest()

def atomic_json(path, value):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=Path(path).parent, delete=False) as out:
        staged = out.name
        json.dump(value, out, ensure_ascii=False, indent=2, sort_keys=True)
        out.flush()
        os.fsync(out.fileno())
    try:
        os.replace(staged, path)
    finally:
        if os.path.exists(staged):
            os.unlink(staged)

def extract_bz2(path, dest_path=None, force=False):
    dest_path = dest_path or (path[:-4] if path.endswith(".bz2") else path + ".extracted")
    if os.path.exists(dest_path) and not force:
        return dest_path
    staged = None
    try:
        with tempfile.NamedTemporaryFile("wb", dir=Path(dest_path).parent, delete=False) as out:
            staged = out.name
            with bz2.open(path, "rb") as source:
                for data in iter(lambda: source.read(4 * 1024 * 1024), b""):
                    out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(staged, dest_path)
        return dest_path
    except (OSError, EOFError) as error:
        print(f"[Extract error] {error}")
        return None
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)

def download_sequential(url, dest_path, chunk_size=1048576, timeout=60, max_retries=1,
                        verify_ssl=True, expected_sha256=None, expected_size=None, version_headers=None):
    Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        headers = {"Accept-Encoding": "identity", **(version_headers or {})}
        with requests.get(url, headers=headers, stream=True, timeout=timeout, verify=verify_ssl) as response:
            if response.status_code != 200:
                raise ValueError(f"Full download returned HTTP {response.status_code}")
            length = int(response.headers.get("Content-Length", 0))
            if expected_size is not None and length and length != expected_size:
                raise ValueError("Remote length changed")
            total = 0
            with tempfile.NamedTemporaryFile("wb", dir=Path(dest_path).parent, delete=False) as out:
                staged = out.name
                for data in response.iter_content(chunk_size=chunk_size):
                    total += len(data)
                    if expected_size is not None and total > expected_size:
                        raise ValueError("Full download exceeded expected size")
                    out.write(data)
                out.flush()
                os.fsync(out.fileno())
            if (length and total != length) or (expected_size is not None and total != expected_size) or total == 0:
                raise ValueError("Incomplete full download")
        if expected_sha256 and calculate_sha256(staged) != expected_sha256.lower():
            raise ValueError("SHA-256 mismatch")
        os.replace(staged, dest_path)
        return True
    except (requests.RequestException, OSError, ValueError) as error:
        print(f"[Download error] {error}")
        return False
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)

class RangeIgnored(Exception):
    pass

def download_parallel(url, dest_path, num_workers=16, chunk_size_mb=4, timeout=30,
                      verify_ssl=True, expected_sha256=None):
    if not 1 <= num_workers <= 64 or not 1 <= chunk_size_mb <= 64:
        raise ValueError("workers and chunk size must be in 1..64")
    Path(dest_path).parent.mkdir(parents=True, exist_ok=True)
    temp_path, meta_path = dest_path + ".tmp", dest_path + ".chunks.json"
    headers = {"Accept-Encoding": "identity"}
    try:
        with requests.head(url, headers=headers, timeout=timeout, verify=verify_ssl, allow_redirects=True) as response:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length", 0))
            ranges = response.headers.get("Accept-Ranges", "").lower() == "bytes"
            etag = response.headers.get("ETag", "")
            modified = response.headers.get("Last-Modified", "")
        version_headers = {"If-Match": etag} if etag and not etag.startswith("W/") else ({"If-Unmodified-Since": modified} if modified else {})
        if total <= 0 or not ranges or not version_headers:
            return download_sequential(url, dest_path, timeout=timeout, verify_ssl=verify_ssl,
                expected_sha256=expected_sha256, expected_size=total or None, version_headers=version_headers)
        chunk_size = chunk_size_mb * 1024 * 1024
        count = (total + chunk_size - 1) // chunk_size
        identity = {"url":url,"size":total,"chunk_size":chunk_size,"version":version_headers,
                    "expected_sha256":expected_sha256}
        completed = {}
        if os.path.exists(temp_path) and os.path.getsize(temp_path) == total and os.path.exists(meta_path):
            try:
                metadata = json.loads(Path(meta_path).read_text(encoding="utf-8"))
                if metadata.get("identity") == identity:
                    with open(temp_path,"rb") as source:
                        for key,digest in metadata.get("completed",{}).items():
                            index = int(key)
                            if str(index) != key or not 0 <= index < count:
                                continue
                            source.seek(index*chunk_size)
                            data = source.read(min(chunk_size,total-index*chunk_size))
                            if hashlib.sha256(data).hexdigest() == digest:
                                completed[key] = digest
            except (OSError,ValueError,TypeError,AttributeError):
                completed = {}
        if not completed:
            with open(temp_path,"wb") as out:
                out.truncate(total)

        def fetch(index):
            start = index * chunk_size
            end = min(start+chunk_size,total)-1
            request_headers = {**headers, **version_headers, "Range":f"bytes={start}-{end}"}
            with requests.get(url, headers=request_headers, stream=True, timeout=timeout, verify=verify_ssl) as response:
                if response.status_code == 200:
                    raise RangeIgnored()
                if response.status_code != 206:
                    raise ValueError(f"Range returned HTTP {response.status_code}; a fresh probe is required")
                if response.headers.get("Content-Range") != f"bytes {start}-{end}/{total}":
                    raise ValueError("Content-Range mismatch")
                if etag and response.headers.get("ETag",etag) != etag:
                    raise ValueError("Resource version changed")
                expected = end-start+1
                if int(response.headers.get("Content-Length", expected)) != expected:
                    raise ValueError("Range Content-Length mismatch")
                data = bytearray()
                for part in response.iter_content(chunk_size=min(expected+1,1024*1024)):
                    data.extend(part)
                    if len(data)>expected:
                        raise ValueError("Oversized range response")
                if len(data)!=expected:
                    raise ValueError("Short range response")
                return index,start,bytes(data)

        try:
            with ThreadPoolExecutor(max_workers=num_workers) as executor, open(temp_path,"r+b") as out:
                futures = [executor.submit(fetch,i) for i in range(count) if str(i) not in completed]
                for future in as_completed(futures):
                    index,start,data = future.result()
                    out.seek(start)
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
                    completed[str(index)] = hashlib.sha256(data).hexdigest()
                    atomic_json(meta_path,{"identity":identity,"completed":completed})
        except RangeIgnored:
            return download_sequential(url,dest_path,timeout=timeout,verify_ssl=verify_ssl,
                expected_sha256=expected_sha256,expected_size=total,version_headers=version_headers)
        if len(completed)!=count or os.path.getsize(temp_path)!=total:
            raise ValueError("Incomplete chunk ledger")
        if expected_sha256 and calculate_sha256(temp_path)!=expected_sha256.lower():
            raise ValueError("SHA-256 mismatch")
        os.replace(temp_path,dest_path)
        if os.path.exists(meta_path):
            os.unlink(meta_path)
        return True
    except (requests.RequestException,OSError,ValueError) as error:
        print(f"[Download error] {error}")
        return False

def main():
    parser = argparse.ArgumentParser(
        description="TerraBound WOF Dataset Downloader (High-Speed Multi-Threaded)",
        formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to config.json")
    parser.add_argument("--country", help="Single ISO country code (e.g. US, JP, SG)")
    parser.add_argument(
        "--countries",
        nargs="+",
        help="Space- or comma-separated ISO country codes (e.g. --countries FR DE JP or --countries SG,KR,JP)",
    )
    parser.add_argument("--batch", action="store_true", help="Download all countries configured in config.json")
    parser.add_argument("--global", dest="download_global", action="store_true", help="Download full global admin SQLite distribution (~8.6GB)")
    parser.add_argument("--workers", type=int, default=16, help="Parallel download workers (default: 16)")
    parser.add_argument("--chunk-size", type=int, default=4, help="Chunk size in MB for parallel downloads (default: 4)")
    parser.add_argument("--output-dir", help="Override output directory")
    parser.add_argument("--mirror", help="Override base mirror URL")
    parser.add_argument("--force", action="store_true", help="Overwrite existing files")
    parser.add_argument("--extract", action="store_true", help="Automatically decompress .bz2 to .db")
    parser.add_argument("--dry-run", action="store_true", help="Print planned download tasks without downloading")
    args = parser.parse_args()

    cfg = load_config(args.config)
    mirrors = cfg.get("mirrors", {})
    dl_cfg = cfg.get("download", {})
    comp_cfg = cfg.get("compliance", {})

    mirror_url = args.mirror or mirrors.get("default", "https://data.geocode.earth/wof/dist/sqlite")
    output_dir = args.output_dir or dl_cfg.get("output_dir", "data/wof_raw")
    verify_ssl = dl_cfg.get("verify_ssl", True)
    timeout = dl_cfg.get("timeout_seconds", 30)
    should_extract = args.extract or dl_cfg.get("auto_extract_bz2", False)
    excluded_countries = set(c.upper() for c in comp_cfg.get("mandatory_excluded_countries", []))
    exclusion_reason = comp_cfg.get(
        "exclusion_reason",
        "Excluded by compliance.mandatory_excluded_countries; supply authoritative custom_overlays instead.",
    )

    if not os.path.isabs(output_dir):
        project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        output_dir = os.path.join(project_root, output_dir)

    os.makedirs(output_dir, exist_ok=True)

    requested_countries = []
    if args.countries:
        for token in args.countries:
            requested_countries.extend(c.strip().upper() for c in token.split(",") if c.strip())
    elif args.country:
        requested_countries = [args.country.strip().upper()]

    tasks = []

    if args.download_global or (not requested_countries and not args.batch and dl_cfg.get("mode") == "global"):
        bundle_name = dl_cfg.get("global_bundle", "whosonfirst-data-admin-latest.db.bz2")
        url = f"{mirror_url.rstrip('/')}/{bundle_name}"
        dest = os.path.join(output_dir, bundle_name)
        tasks.append((bundle_name, url, dest, "Global Full Admin SQLite Distribution (~8.6GB)", "GLOBAL"))
    elif requested_countries:
        for iso in requested_countries:
            if iso in excluded_countries:
                print(f"[Compliance Notice] Skipping '{iso}': {exclusion_reason}")
                continue
            filename = f"whosonfirst-data-admin-{iso.lower()}-latest.db.bz2"
            url = f"{mirror_url.rstrip('/')}/{filename}"
            dest = os.path.join(output_dir, filename)
            tasks.append((filename, url, dest, f"Country {iso} Admin SQLite", iso))
    elif args.batch or dl_cfg.get("mode") == "countries":
        target_countries = dl_cfg.get("target_countries", ["US", "JP", "DE", "FR", "GB"])
        for iso in target_countries:
            iso_up = iso.upper()
            if iso_up in excluded_countries:
                continue
            filename = f"whosonfirst-data-admin-{iso_up.lower()}-latest.db.bz2"
            url = f"{mirror_url.rstrip('/')}/{filename}"
            dest = os.path.join(output_dir, filename)
            tasks.append((filename, url, dest, f"Country {iso_up} Admin SQLite", iso_up))

    if not tasks:
        print("[Notice] No tasks specified. Use --global, --batch, or --countries.")
        parser.print_help()
        return

    print("=========================================================")
    print("   TerraBound WOF Dataset Downloader (High-Throughput)")
    print("=========================================================")
    print(f"Mirror URL:   {mirror_url}")
    print(f"Output Dir:   {output_dir}")
    print(f"Concurrency:  {args.workers} workers ({args.chunk_size}MB chunk)")
    print(f"Auto-Extract: {should_extract}")
    print(f"Total Tasks:  {len(tasks)}")
    print("---------------------------------------------------------")

    failed = False
    for i, (fname, url, dest, desc, iso) in enumerate(tasks, 1):
        print(f"\n[{i}/{len(tasks)}] {desc} ({fname})")
        print(f"  URL:    {url}")
        print(f"  Target: {dest}")

        if args.dry_run:
            continue

        file_ready = False
        if os.path.exists(dest) and not args.force:
            print(f"  [Skipped Download] File already exists: {dest} ({os.path.getsize(dest):,} bytes)")
            expected = dl_cfg.get("sha256", {}).get(fname)
            file_ready = bool(expected and calculate_sha256(dest) == expected.lower())
            if not file_ready:
                print("[Error] Existing file is unverified; supply expected sha256 or use --force")
                failed = True
        else:
            success = download_parallel(url, dest, num_workers=args.workers, chunk_size_mb=args.chunk_size, timeout=timeout, verify_ssl=verify_ssl, expected_sha256=dl_cfg.get("sha256", {}).get(fname))
            if success:
                file_ready = True
            else:
                print(f"  [Error] Failed download for {fname}")
                failed = True

        if file_ready and should_extract and dest.endswith(".bz2"):
            if not extract_bz2(dest, force=args.force):
                failed = True

    print("\n=========================================================")
    print("All download tasks finished.")
    if failed:
        raise SystemExit(1)

if __name__ == "__main__":
    main()
