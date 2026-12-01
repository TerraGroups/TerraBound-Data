#!/usr/bin/env python3
"""
TerraBound OpenStreetMap (OSM) Multilingual & Cross-Verification Enricher:
Fetches independent multilingual `name:<lang>` tags, `ISO3166-2`, and `wikidata` QIDs
from OpenStreetMap via:
  1. Overpass API tag-indexed batch queries (`relation["boundary"="administrative"]["wikidata"~"..."]`)
     with automatic mirror fallback and checkpointing
  2. Optional Nominatim API search (`--nominatim-missing`) for entities lacking `wd:id`

Outputs: data/i18n_work/osm_i18n.json (resumable, config-driven via i18n/config.json)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from geojson_stream import features as geojson_features

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = ROOT / "i18n/config.json"
DEFAULT_ENRICHMENT = ROOT / "data/i18n_work/concordance_enrichment.json"
DEFAULT_OUTPUT = ROOT / "data/i18n_work/osm_i18n.json"

OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]
NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
HEADERS = {
    "User-Agent": "TerraBound-OSM-Enricher/0.1.0 (https://github.com/TerraGroups/TerraBound)",
    "Accept": "application/json",
}
PROXIES = {
    k: v
    for k, v in (
        ("http", os.environ.get("HTTP_PROXY")),
        ("https", os.environ.get("HTTPS_PROXY")),
    )
    if v
}


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def extract_osm_langs(tags: dict[str, str], languages: list[dict]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for lang in languages:
        code = lang["code"]
        for tag in lang.get("osm_tags", [f"name:{code}"]):
            val = tags.get(tag)
            if isinstance(val, str) and val.strip():
                out[code] = {"value": val.strip(), "source": "osm"}
                break
    return out


def query_overpass_wikidata_batch(
    qids: list[str], session: requests.Session, mirror_idx: int = 0
) -> list[dict]:
    regex = "^(" + "|".join(qids) + ")$"
    ql = (
        "[out:json][timeout:45];\n"
        f'(relation["boundary"="administrative"]["wikidata"~"{regex}"];'
        f'node["place"]["wikidata"~"{regex}"];);\n'
        "out tags;"
    )
    for attempt in range(len(OVERPASS_MIRRORS) * 2):
        url = OVERPASS_MIRRORS[(mirror_idx + attempt) % len(OVERPASS_MIRRORS)]
        try:
            resp = session.post(url, data={"data": ql}, headers=HEADERS, proxies=PROXIES, timeout=55)
            if resp.status_code == 200:
                return resp.json().get("elements", [])
            if resp.status_code in (429, 502, 503, 504):
                time.sleep(2.0 * (attempt + 1))
                continue
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return []


def collect_entities(
    input_path: Path, enrichment_db: dict, countries_filter: set[str] | None
) -> dict[str, dict]:
    entities: dict[str, dict] = {}
    for feat in geojson_features(input_path):
        props = feat.get("properties") or {}
        c_obj = props.get("adm0") or {}
        c_code = str(c_obj.get("code", "")).upper().strip()
        if countries_filter and c_code not in countries_filter:
            continue
        p_name = str(((props.get("adm1") or {}).get("name") or {}).get("en") or "").strip()
        c_en = str((c_obj.get("name") or {}).get("en") or c_code).strip()
        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            unit = props.get(level)
            if not unit:
                continue
            sid = unit["stable_id"]
            if sid in entities:
                continue
            conc = dict(unit.get("concordances") or {})
            if sid == props.get("stable_id") and props.get("concordances"):
                conc.update({k: v for k, v in props["concordances"].items() if v is not None})
            enr = enrichment_db.get(sid) or {}
            wd = conc.get("wd") or enr.get("wd")
            if not (isinstance(wd, str) and wd.startswith("Q")):
                wd = None
            en_name = str((unit.get("name") or {}).get("en") or "").strip()
            entities[sid] = {
                "stable_id": sid,
                "level": level,
                "country": c_code,
                "country_en": c_en,
                "province_en": p_name if level in ("adm2", "adm3", "adm4") else "",
                "en_name": en_name,
                "wd": wd,
            }
    return entities


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db")
    parser.add_argument("--input", type=Path, required=True, help="Schema 1 GeoJSON")
    parser.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--countries", help="Optional comma-separated ISO2 country filter")
    parser.add_argument("--batch-size", type=int, default=60, help="Wikidata QIDs per Overpass query")
    parser.add_argument("--max-batches", type=int, default=0, help="Max Overpass batches (0 = all)")
    parser.add_argument("--nominatim-missing", action="store_true", help="Query Nominatim for entities without wd:id")
    parser.add_argument("--nominatim-limit", type=int, default=200, help="Max Nominatim requests per run")
    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="enable_osm", action="store_const", const=True, help="Enable ODbL-1.0 OSM Overpass/Nominatim enrichment")
    osm_grp.add_argument("--disable-osm", dest="enable_osm", action="store_const", const=False, help="Disable ODbL-1.0 OSM enrichment")
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    osm_enabled = bool((cfg.get("source_switches") or {}).get("osm", False)) if args.enable_osm is None else bool(args.enable_osm)
    if not osm_enabled:
        print(
            "[SKIP] OSM enrichment is disabled (ODbL-1.0 switch is off; "
            "pass --enable-osm or set source_switches.osm=true in i18n/config.json to run).",
            flush=True,
        )
        return
    languages = cfg.get("languages", [])
    countries_filter = {c.strip().upper() for c in args.countries.split(",") if c.strip()} if args.countries else None
    enrichment_db = json.loads(args.enrichment.read_text(encoding="utf-8")) if args.enrichment.is_file() else {}
    osm_db: dict[str, dict] = json.loads(args.output.read_text(encoding="utf-8")) if args.output.is_file() else {}

    print(f"Collecting entities from {args.input}...", flush=True)
    entities = collect_entities(args.input, enrichment_db, countries_filter)

    # Map wd -> list[sid] for entities not yet fetched in osm_db
    wd_to_sids: dict[str, list[str]] = {}
    for sid, ent in entities.items():
        if ent["wd"] and sid not in osm_db:
            wd_to_sids.setdefault(ent["wd"], []).append(sid)

    qids = sorted(wd_to_sids)
    batches = [qids[i : i + args.batch_size] for i in range(0, len(qids), args.batch_size)]
    if args.max_batches > 0:
        batches = batches[: args.max_batches]

    session = requests.Session()
    matched_overpass = 0
    if batches:
        print(f"[OSM Overpass] Querying {len(qids):,} QIDs in {len(batches)} batches...", flush=True)
        for idx, batch in enumerate(batches, 1):
            elements = query_overpass_wikidata_batch(batch, session, mirror_idx=idx)
            by_wd: dict[str, dict] = {}
            for el in elements:
                tags = el.get("tags") or {}
                wd = tags.get("wikidata")
                if not wd:
                    continue
                # Prefer boundary=administrative relation over node
                if wd not in by_wd or el.get("type") == "relation":
                    by_wd[wd] = el
            for qid in batch:
                el = by_wd.get(qid)
                if not el:
                    for sid in wd_to_sids[qid]:
                        osm_db[sid] = {"_osm": {"status": "not_found"}}
                    continue
                tags = el.get("tags") or {}
                lang_map = extract_osm_langs(tags, languages)
                meta = {"osm_id": f"{el.get('type')}/{el.get('id')}", "wikidata": qid}
                if tags.get("ISO3166-2"):
                    meta["iso"] = tags["ISO3166-2"]
                for sid in wd_to_sids[qid]:
                    entry = dict(lang_map)
                    entry["_osm"] = meta
                    osm_db[sid] = entry
                    if lang_map:
                        matched_overpass += 1
            if idx % 25 == 0 or idx == len(batches):
                save_json_atomic(args.output, osm_db)
                print(f"  [OSM Overpass] Batch {idx}/{len(batches)}, entities_with_tags={matched_overpass:,}", flush=True)
            time.sleep(0.6)

    if args.nominatim_missing:
        missing = [
            ent for sid, ent in entities.items()
            if not ent["wd"] and sid not in osm_db and ent["en_name"]
        ][: args.nominatim_limit]
        print(f"[OSM Nominatim] Querying {len(missing)} entities without wd:id...", flush=True)
        nom_hits = 0
        for idx, ent in enumerate(missing, 1):
            parts = [ent["en_name"]]
            if ent["province_en"]:
                parts.append(ent["province_en"])
            parts.append(ent["country_en"])
            try:
                r = session.get(
                    NOMINATIM_SEARCH_URL,
                    params={"q": ", ".join(parts), "format": "jsonv2", "namedetails": 1, "extratags": 1, "limit": 1},
                    headers=HEADERS,
                    proxies=PROXIES,
                    timeout=20,
                )
                if r.status_code == 200 and r.json():
                    item = r.json()[0]
                    tags = {}
                    tags.update(item.get("namedetails") or {})
                    tags.update(item.get("extratags") or {})
                    lang_map = extract_osm_langs(tags, languages)
                    entry = dict(lang_map)
                    entry["_osm"] = {
                        "osm_id": f"{item.get('osm_type')}/{item.get('osm_id')}",
                        "wikidata": tags.get("wikidata"),
                    }
                    osm_db[ent["stable_id"]] = entry
                    if lang_map or tags.get("wikidata"):
                        nom_hits += 1
                else:
                    osm_db[ent["stable_id"]] = {"_osm": {"status": "not_found"}}
            except Exception:
                pass
            if idx % 25 == 0:
                save_json_atomic(args.output, osm_db)
            time.sleep(1.1)
        print(f"[OSM Nominatim] Recovered {nom_hits} entries.", flush=True)

    save_json_atomic(args.output, osm_db)
    print(f"Saved {len(osm_db):,} OSM records to {args.output}", flush=True)
    if getattr(args, "db", None) and args.db.is_file():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from db_manager import open_db, sync_config_to_db, upsert_identifier, upsert_translation, utc_now

        conn = open_db(args.db)
        try:
            _, lang_rules = sync_config_to_db(conn, args.config)
            now = utc_now()
            db_rows = 0
            for sid, entry in osm_db.items():
                if not isinstance(entry, dict) or not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                    continue
                meta = entry.get("_osm") or {}
                if meta.get("osm_id"):
                    upsert_identifier(conn, sid, "osm", meta["osm_id"], "osm")
                if meta.get("iso"):
                    upsert_identifier(conn, sid, "iso3166_2", str(meta["iso"]).upper(), "osm")
                for lc, vo in entry.items():
                    if not lc.startswith("_") and lc in lang_rules and isinstance(vo, dict) and vo.get("value"):
                        upsert_translation(conn, sid, lc, "osm", vo["value"], lang_rules, now)
                        db_rows += 1
            conn.commit()
            print(f"[DB] Upserted {db_rows:,} OSM translations into {args.db}", flush=True)
        finally:
            conn.close()


if __name__ == "__main__":
    main()
