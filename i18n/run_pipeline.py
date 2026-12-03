#!/usr/bin/env python3
"""
TerraBound SQLite-First i18n Pipeline Orchestrator:
All intermediate ingestion, enrichment, resolution, conflict auditing, and manual
overrides flow directly through `data/i18n_work/terrabound_i18n.db`.
Only the final runtime language packs (`data/i18n/*.json`, without
`fallback_langs`) are exported as JSON for the Rust/FFI/Python SDK.

Supported Stages (Permissive Sources Only):
  1. init-import        : Create/sync SQLite schema & import Schema 1 GeoJSON (+ optional legacy caches)
  2. cldr               : Fetch Unicode CLDR territories + subdivisions -> SQLite (`Unicode License`)
  3. enrich-ids         : Recover missing `gn:id` & `wd:id` via GeoNames (`CC-BY 4.0`) + Wikidata (`CC0`)
  4. wikidata-standards : Fetch `P300` (`ISO 3166-2`) & 40+ national division codes from Wikidata (`CC0`)
  5. sitelinks          : Fetch Wikidata labels/claims/sitelinks (`CC0`) + GeoNames `alternateNamesV2` (`CC-BY 4.0`)
  6. evidence           : Extract verified Wikipedia list/table bilingual evidence -> SQLite
  7. transliterate      : Run deterministic linguistic transliteration on remaining gaps -> SQLite (`MIT`)
  8. opencc             : Upgrade `zh-hk` gaps from verified `zh` names via OpenCC `s2hk` (`Apache-2.0`)
  9. resolve            : Recompute `resolved_names`, verified status & conflicts inside SQLite
 10. export             : Export final clean runtime JSON packs (without `fallback_langs`)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
I18N_TOOLS = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "data/i18n_work/terrabound_i18n.db"
DEFAULT_CONFIG = I18N_TOOLS / "config.json"

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def run_step(cmd: list[str]) -> None:
    print(f">>> Running: {' '.join(cmd)}", flush=True)
    subprocess.run(cmd, cwd=ROOT, check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--input", type=Path, default=ROOT / "temp/stitched_global_latest.geojson")
    parser.add_argument("--output", type=Path, default=ROOT / "data/i18n")
    parser.add_argument("--geonames-all", type=Path, default=ROOT / "data/geonames/allCountries.txt")
    parser.add_argument("--alternate-names", type=Path, default=ROOT / "data/geonames/alternateNamesV2.txt")
    parser.add_argument(
        "--stages",
        default="transliterate,opencc,resolve,export",
        help=(
            "Comma-separated stages: init-import,cldr,enrich-ids,wikidata-standards,"
            "sitelinks,evidence,transliterate,opencc,resolve,export"
        ),
    )
    parser.add_argument("--import-caches-dir", type=Path)
    parser.add_argument("--evidence-countries")
    parser.add_argument("--search-entities", action="store_true")
    parser.add_argument("--search-wikidata", action="store_true", help="Enable Wikidata wbsearchentities during enrich-ids")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    valid_stages = {
        "init-import",
        "cldr",
        "enrich-ids",
        "wikidata-standards",
        "sitelinks",
        "evidence",
        "transliterate",
        "opencc",
        "resolve",
        "export",
    }
    stages = [s.strip() for s in args.stages.split(",") if s.strip()]
    unknown = [s for s in stages if s not in valid_stages]
    if unknown:
        raise ValueError(f"Unknown pipeline stage(s) {unknown}; valid stages: {sorted(valid_stages)}")

    sys.path.insert(0, str(I18N_TOOLS))
    from db_manager import open_db

    py = sys.executable
    started = datetime.now(timezone.utc).isoformat()

    if "init-import" in stages:
        cmd = [
            py, "-u", str(I18N_TOOLS / "db_manager.py"),
            "--db", str(args.db),
            "--config", str(args.config),
            "init-import", "--input", str(args.input),
        ]
        if args.import_caches_dir:
            cmd.extend(["--import-caches-dir", str(args.import_caches_dir)])
        run_step(cmd)

    if "cldr" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "enrich_concordances.py"),
            "cldr", "--config", str(args.config), "--db", str(args.db),
        ])

    if "enrich-ids" in stages:
        cmd = [
            py, "-u", str(I18N_TOOLS / "enrich_concordances.py"),
            "enrich-ids",
            "--config", str(args.config),
            "--db", str(args.db),
            "--input", str(args.input),
            "--resolve-countries",
            "--resolve-wd-from-gn",
        ]
        if args.geonames_all.is_file():
            cmd.extend(["--geonames-all", str(args.geonames_all)])
        if args.search_wikidata:
            cmd.append("--search-wikidata")
        run_step(cmd)

    if "wikidata-standards" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "enrich_wikidata_standards.py"),
            "--db", str(args.db),
            "--workers", str(args.workers),
        ])

    if "sitelinks" in stages:
        cmd = [
            py, "-u", str(I18N_TOOLS / "fetch_concordance_i18n.py"),
            "--config", str(args.config),
            "--db", str(args.db),
            "--input", str(args.input),
            "--refresh-sitelinks",
        ]
        if args.alternate_names.is_file():
            cmd.extend(["--alternate-names", str(args.alternate_names)])
        run_step(cmd)

    if "evidence" in stages:
        cmd = [
            py, "-u", str(I18N_TOOLS / "evidence_enricher.py"),
            "--config", str(args.config),
            "--db", str(args.db),
            "--input", str(args.input),
            "--workers", str(args.workers),
        ]
        if args.evidence_countries:
            cmd.extend(["--countries", args.evidence_countries])
        if args.search_entities:
            cmd.append("--search-entities")
        run_step(cmd)

    if "transliterate" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "transliterator.py"),
            "--config", str(args.config),
            "--db", str(args.db),
        ])

    if "opencc" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "enrich_zhhk_opencc.py"),
            "--config", str(args.config),
            "--db", str(args.db),
        ])

    if "resolve" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "db_manager.py"),
            "--db", str(args.db),
            "--config", str(args.config),
            "resolve",
        ])

    if "export" in stages:
        run_step([
            py, "-u", str(I18N_TOOLS / "db_manager.py"),
            "--db", str(args.db),
            "--config", str(args.config),
            "export", "--output", str(args.output),
        ])

    conn = open_db(args.db)
    try:
        conn.execute(
            "INSERT INTO pipeline_runs(stage, started_at, finished_at, details_json) VALUES (?, ?, ?, ?)",
            (
                "pipeline",
                started,
                datetime.now(timezone.utc).isoformat(),
                json.dumps({"stages": stages}),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    print(f"SQLite-first pipeline finished (stages={stages}) -> {args.db}", flush=True)


if __name__ == "__main__":
    main()
