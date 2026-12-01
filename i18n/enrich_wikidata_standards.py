#!/usr/bin/env python3
"""
Enrich `entity_identifiers` in `terrabound_i18n.db` with national and international
administrative division standard codes fetched in batch from Wikidata (`wbgetentities`).

Reads all distinct `wd` QIDs from `entity_identifiers`, caches raw extracted claims in
`data/i18n_work/wikidata_standards_cache.json` (resumable), and inserts verified standard
codes into `entity_identifiers` with `provenance = 'wikidata_<pid>'`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = ROOT / "data" / "i18n_work" / "terrabound_i18n.db"
DEFAULT_CACHE = ROOT / "data" / "i18n_work" / "wikidata_standards_cache.json"

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
HEADERS = {"User-Agent": "TerraBound-ETL/0.1.0 (https://github.com/TerraGroups/TerraBound)"}
PROXIES = {
    k: v
    for k, v in (
        ("http", os.environ.get("HTTP_PROXY")),
        ("https", os.environ.get("HTTPS_PROXY")),
    )
    if v
}

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

# Verified Wikidata property -> entity_identifiers.id_type
WIKIDATA_STANDARD_PROPS: dict[str, str] = {
    # International / Regional
    "P297": "iso3166_1_a2",
    "P298": "iso3166_1_a3",
    "P300": "iso3166_2",
    "P8119": "hasc",
    "P605": "nuts",
    "P782": "lau",
    "P901": "fips_10_4",
    "P8714": "gadm",
    "P1937": "un_locode",
    "P402": "osm",
    # Japan
    "P429": "jp_jis",
    # United States
    "P5087": "us_fips_state",
    "P5086": "us_state_abbr",
    "P882": "us_fips",
    "P774": "us_fips_55_3",
    "P590": "us_gnis",
    # Australia
    "P10112": "au_asgs_2021",
    "P4093": "au_asgs_2016",
    "P4014": "au_asgs_2011",
    "P4094": "au_asgc_2006",
    # China
    "P442": "cn_stats_code",
    "P13971": "cn_mca_code",
    # Brazil
    "P1585": "br_ibge",
    "P6555": "br_tse",
    # France
    "P2585": "fr_insee_region",
    "P2586": "fr_insee_dept",
    "P374": "fr_insee",
    "P8422": "fr_ehess",
    # Germany
    "P439": "de_ags",
    "P440": "de_ags_district",
    "P1388": "de_rs",
    # United Kingdom
    "P836": "gb_gss",
    # Russia
    "P721": "ru_okato",
    "P764": "ru_oktmo",
    "P10464": "ru_kladr",
    # Mexico & Colombia
    "P1976": "mx_inegi",
    "P7325": "co_dane",
    # Other Europe (PL, SE, ES, IT, NL, CH, UA, RO, HU)
    "P1653": "pl_terc",
    "P507": "se_scb_county",
    "P775": "se_scb_urban",
    "P10708": "se_scb_settlement",
    "P772": "es_ine",
    "P635": "it_istat",
    "P382": "nl_cbs",
    "P771": "ch_bfs",
    "P1077": "ua_koatuu",
    "P843": "ro_siruta",
    "P939": "hu_ksh",
    # Asia & Middle East (IN, ID, TH, VN, PH, TR, IR)
    "P12747": "in_lgd_state",
    "P12746": "in_lgd_district",
    "P5578": "in_census_2011",
    "P3213": "in_census_2001",
    "P1588": "id_bps",
    "P2588": "id_kemendagri",
    "P1067": "th_tis1099",
    "P14879": "vn_gso",
    "P988": "ph_psgc",
    "P14358": "tr_province",
    "P1010": "ir_amar",
}


def _extract_claim_values(claims: dict[str, Any], pid: str) -> list[str]:
    """Extract current (non-deprecated, preferring no P582 end-time) string values for pid."""
    clist = claims.get(pid)
    if not isinstance(clist, list):
        return []
    current: list[str] = []
    historical: list[str] = []
    for c in clist:
        if not isinstance(c, dict) or c.get("rank") == "deprecated":
            continue
        ms = c.get("mainsnak") or {}
        dv = ms.get("datavalue") or {}
        val = dv.get("value")
        if not isinstance(val, str):
            continue
        val = val.strip()
        if not val:
            continue
        if pid == "P402":
            val = f"relation/{val}"
        quals = c.get("qualifiers") or {}
        if "P582" in quals:
            if val not in historical:
                historical.append(val)
        else:
            if val not in current:
                current.append(val)
    return current if current else historical[:1]


def fetch_batch(batch_qids: list[str]) -> dict[str, dict[str, list[str]]]:
    params = {
        "action": "wbgetentities",
        "ids": "|".join(batch_qids),
        "props": "claims",
        "format": "json",
    }
    for attempt in range(1, 5):
        try:
            r = requests.get(
                WIKIDATA_API, params=params, headers=HEADERS, proxies=PROXIES, timeout=30
            )
            if r.status_code == 200:
                entities = r.json().get("entities", {})
                out: dict[str, dict[str, list[str]]] = {}
                for qid in batch_qids:
                    ent = entities.get(qid) or {}
                    claims = ent.get("claims") or {}
                    extracted: dict[str, list[str]] = {}
                    for pid in WIKIDATA_STANDARD_PROPS:
                        vals = _extract_claim_values(claims, pid)
                        if vals:
                            extracted[pid] = vals
                    out[qid] = extracted
                return out
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * attempt)
                continue
        except Exception:
            time.sleep(1.5 * attempt)
    return {}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Enrich entity_identifiers in terrabound_i18n.db with national/international codes from Wikidata."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=50)
    args = parser.parse_args()

    conn = sqlite3.connect(str(args.db))
    rows = conn.execute(
        "SELECT stable_id, id_value FROM entity_identifiers WHERE id_type = 'wd'"
    ).fetchall()
    qid_to_sids: dict[str, list[str]] = {}
    for sid, qid in rows:
        if isinstance(qid, str) and qid.startswith("Q"):
            qid_to_sids.setdefault(qid, []).append(sid)

    all_qids = sorted(qid_to_sids.keys())
    print(f"Found {len(all_qids)} distinct Wikidata QIDs across {len(rows)} entity links.")

    cache: dict[str, dict[str, list[str]]] = {}
    if args.cache.is_file():
        try:
            cache = json.loads(args.cache.read_text(encoding="utf-8"))
            print(f"Loaded {len(cache)} cached QIDs from {args.cache}")
        except Exception:
            cache = {}

    missing = [q for q in all_qids if q not in cache]
    print(f"Need to fetch {len(missing)} QIDs from Wikidata...")

    if missing:
        batches = [
            missing[i : i + args.batch_size]
            for i in range(0, len(missing), args.batch_size)
        ]
        done_batches = 0
        fetched_qids = 0
        t0 = time.time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = {pool.submit(fetch_batch, b): b for b in batches}
            for fut in as_completed(futs):
                res = fut.result()
                if res:
                    cache.update(res)
                    fetched_qids += len(res)
                done_batches += 1
                if done_batches % 50 == 0 or done_batches == len(batches):
                    args.cache.parent.mkdir(parents=True, exist_ok=True)
                    args.cache.write_text(
                        json.dumps(cache, ensure_ascii=False), encoding="utf-8"
                    )
                    elapsed = time.time() - t0
                    print(
                        f"  [{done_batches}/{len(batches)} batches] cached={len(cache)}/{len(all_qids)} ({elapsed:.1f}s)"
                    )

    print("Inserting discovered standard identifiers into SQLite...")
    before_total = conn.execute("SELECT COUNT(*) FROM entity_identifiers").fetchone()[0]
    to_insert: list[tuple[str, str, str, str, float]] = []
    for qid, sids in qid_to_sids.items():
        props = cache.get(qid)
        if not props:
            continue
        for pid, vals in props.items():
            id_type = WIKIDATA_STANDARD_PROPS.get(pid)
            if not id_type:
                continue
            prov = f"wikidata_{pid.lower()}"
            for val in vals:
                for sid in sids:
                    to_insert.append((sid, id_type, val, prov, 1.0))

    with conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO entity_identifiers(stable_id, id_type, id_value, provenance, confidence)
            VALUES (?, ?, ?, ?, ?)
            """,
            to_insert,
        )
        conn.execute(
            """
            INSERT INTO pipeline_runs(stage, started_at, finished_at, details_json)
            VALUES ('enrich_wikidata_standards', datetime('now'), datetime('now'), ?)
            """,
            (json.dumps({"qids": len(all_qids), "candidate_rows": len(to_insert)}),),
        )

    after_total = conn.execute("SELECT COUNT(*) FROM entity_identifiers").fetchone()[0]
    print(f"Done! entity_identifiers rows: {before_total} -> {after_total} (+{after_total - before_total})")

    print("\n=== Updated id_type counts ===")
    for r in conn.execute(
        "SELECT id_type, COUNT(*) FROM entity_identifiers GROUP BY id_type ORDER BY COUNT(*) DESC"
    ):
        print(f"  {r[0]:20s}: {r[1]}")
    conn.close()


if __name__ == "__main__":
    main()
