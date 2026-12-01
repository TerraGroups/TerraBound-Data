#!/usr/bin/env python3
"""
Ingest `dr5hn/countries-states-cities-database` (`data/dr5hn/`) into `terrabound_i18n.db`:
- Stores all 250 countries, 5,327 states, 14,058 counties, and 171,264 cities with
  coordinates (`lat`, `lon`), `wikiDataId`, `iso3166_2`, and `translations_json`
  into `dr5hn_places`.
- Matches records against `entities` via ISO 3166-1/2, Wikidata QID, or spatial
  point-in-polygon (`shapely.STRtree` on `stitched_global_latest.geojson`) + name.
- Imports script-validated multilingual names into `translations` (`source_code='dr5hn'`).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any

from shapely.geometry import Point, shape
from shapely.strtree import STRtree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "i18n"))

from db_manager import (
    is_script_valid,
    open_db,
    resolve_source_switches,
    sanitize_translation_value,
    sync_config_to_db,
    utc_now,
)
from geojson_stream import features as geojson_features
from transliterator import normalize_core_place_name

DEFAULT_DB = ROOT / "data" / "i18n_work" / "terrabound_i18n.db"
DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_GEOJSON = ROOT / "temp" / "stitched_global_latest.geojson"
DEFAULT_DR5HN_DIR = ROOT / "data" / "dr5hn"

DR5HN_LANG_MAP = {
    "zh-CN": "zh",
    "ja": "ja",
    "ko": "ko",
    "fr": "fr",
    "es": "es",
    "de": "de",
    "ru": "ru",
    "ar": "ar",
}

LEVEL_RANK = {"adm4": 0, "adm3": 1, "adm2": 2, "adm1": 3, "adm0": 4}

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def _norm_name(s: str) -> str:
    return normalize_core_place_name(s) or re.sub(r"\s+", " ", str(s or "").strip()).lower()


def _parse_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def build_spatial_index(geojson_path: Path):
    if not geojson_path.is_file():
        return None, [], []
    geoms = []
    meta: list[tuple[str, str, str, str]] = []
    for feat in geojson_features(geojson_path):
        props = feat.get("properties") or {}
        geom_dict = feat.get("geometry")
        if not geom_dict:
            continue
        adm0 = props.get("adm0") if isinstance(props.get("adm0"), dict) else {}
        cc = str(adm0.get("code") or props.get("country_code") or "").strip().upper()
        for level in ("adm4", "adm3", "adm2", "adm1", "adm0"):
            unit = props.get(level)
            if not isinstance(unit, dict):
                continue
            sid = unit.get("stable_id")
            if not sid:
                continue
            name_obj = unit.get("name")
            en_nm = str(name_obj.get("en") or name_obj.get("local") or "") if isinstance(name_obj, dict) else str(name_obj or "")
            try:
                g = shape(geom_dict)
            except Exception:
                break
            geoms.append(g)
            meta.append((sid, cc, level, en_nm))
            break
    return (STRtree(geoms) if geoms else None), geoms, meta


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--geojson", type=Path, default=DEFAULT_GEOJSON)
    parser.add_argument("--dr5hn-dir", type=Path, default=DEFAULT_DR5HN_DIR)
    dr_grp = parser.add_mutually_exclusive_group()
    dr_grp.add_argument("--enable-dr5hn", dest="enable_dr5hn", action="store_const", const=True, help="Enable ODbL-1.0 CSC-DB (`dr5hn`) ingestion")
    dr_grp.add_argument("--disable-dr5hn", dest="enable_dr5hn", action="store_const", const=False, help="Disable ODbL-1.0 CSC-DB (`dr5hn`) ingestion")
    args = parser.parse_args()

    cfg_raw = json.loads(args.config.read_text(encoding="utf-8")) if args.config.is_file() else {}
    switches = resolve_source_switches(cfg_raw, enable_dr5hn=args.enable_dr5hn)
    if not switches["dr5hn"]:
        print(
            "[SKIP] dr5hn (CSC-DB) ingestion is disabled (ODbL-1.0 switch is off; "
            "pass --enable-dr5hn or set source_switches.dr5hn=true in i18n/config.json to run).",
            flush=True,
        )
        return

    if not args.dr5hn_dir.is_dir():
        print(f"[SKIP] dr5hn directory not found: {args.dr5hn_dir}", flush=True)
        return

    conn = open_db(args.db)
    _cfg, lang_rules = sync_config_to_db(conn, args.config)

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS dr5hn_places (
            dr5hn_uid TEXT PRIMARY KEY,
            level TEXT NOT NULL,
            country_code TEXT,
            state_code TEXT,
            name TEXT NOT NULL,
            native_name TEXT,
            lat REAL,
            lon REAL,
            wd_qid TEXT,
            iso3166_2 TEXT,
            fips_code TEXT,
            matched_stable_id TEXT REFERENCES entities(stable_id) ON DELETE SET NULL,
            match_method TEXT,
            translations_json TEXT,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_dr5hn_cc_level ON dr5hn_places(country_code, level);
        CREATE INDEX IF NOT EXISTS idx_dr5hn_sid ON dr5hn_places(matched_stable_id);
        CREATE INDEX IF NOT EXISTS idx_dr5hn_qid ON dr5hn_places(wd_qid);
        """
    )

    country_by_iso: dict[str, str] = {
        r[0].upper(): r[1]
        for r in conn.execute("SELECT country_code, stable_id FROM entities WHERE level = 'adm0'")
    }
    iso2_to_sid: dict[str, str] = {
        r[0].upper(): r[1]
        for r in conn.execute(
            "SELECT ei.id_value, e.stable_id FROM entity_identifiers ei "
            "JOIN entities e ON e.stable_id = ei.stable_id WHERE ei.id_type = 'iso3166_2'"
        )
    }
    qid_to_sid: dict[str, str] = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT ei.id_value, e.stable_id FROM entity_identifiers ei "
            "JOIN entities e ON e.stable_id = ei.stable_id WHERE ei.id_type = 'wd'"
        )
    }
    sid_to_en: dict[str, str] = {
        r[0]: _norm_name(r[1])
        for r in conn.execute("SELECT stable_id, en_default FROM entities")
    }
    prov_by_cc_name: dict[tuple[str, str], str] = {
        (r[0].upper(), _norm_name(r[1])): r[2]
        for r in conn.execute("SELECT country_code, en_default, stable_id FROM entities WHERE level = 'adm1'")
    }

    print(f"Building spatial index from {args.geojson}...")
    tree, geoms, meta = build_spatial_index(args.geojson)
    print(f"Spatial index ready ({len(geoms)} polygons).")

    countries = json.loads((args.dr5hn_dir / "countries.json").read_text(encoding="utf-8"))
    states = json.loads((args.dr5hn_dir / "states.json").read_text(encoding="utf-8"))
    counties = json.loads((args.dr5hn_dir / "counties.json").read_text(encoding="utf-8"))
    csc = json.loads((args.dr5hn_dir / "countries+states+cities.json").read_text(encoding="utf-8"))

    now = utc_now()
    place_rows: list[tuple[Any, ...]] = []
    trans_rows: list[tuple[Any, ...]] = []
    stats = {"country_iso": 0, "iso3166_2": 0, "qid": 0, "prov_name": 0, "spatial_pip": 0, "unmatched": 0}

    def add_translations(sid: str, name_en: str, translations: dict[str, Any] | None) -> None:
        clean_en = sanitize_translation_value(name_en, "en", "dr5hn") if name_en else None
        if clean_en:
            rule = lang_rules.get("en")
            if rule and is_script_valid(clean_en, rule["require_non_ascii"], rule["script_regex"]):
                trans_rows.append((sid, "en", "dr5hn", clean_en, 1, 1, "dr5hn:en", now))
        if not isinstance(translations, dict):
            return
        for src_k, lc in DR5HN_LANG_MAP.items():
            raw_val = str(translations.get(src_k) or "").strip()
            clean_val = sanitize_translation_value(raw_val, lc, "dr5hn") if raw_val else None
            if not clean_val:
                continue
            rule = lang_rules.get(lc)
            if rule and is_script_valid(clean_val, rule["require_non_ascii"], rule["script_regex"]):
                trans_rows.append((sid, lc, "dr5hn", clean_val, 1, 1, f"dr5hn:{src_k}", now))

    def spatial_match(lat: float | None, lon: float | None, cc: str, expected_levels: set[str], name_en: str) -> str | None:
        if tree is None or lat is None or lon is None:
            return None
        target_norm = _norm_name(name_en)
        if not target_norm:
            return None
        pt = Point(lon, lat)
        best = None
        for idx in tree.query(pt):
            if geoms[idx].covers(pt):
                sid, m_cc, lvl, _ = meta[idx]
                if cc and m_cc != cc:
                    continue
                if lvl in expected_levels and sid_to_en.get(sid, "") == target_norm:
                    return sid
                rank = LEVEL_RANK.get(lvl, 9)
                if best is None or rank < best[0]:
                    best = (rank, sid)
        if best is not None and sid_to_en.get(best[1], "") == target_norm:
            return best[1]
        return None

    # 1. Countries
    for c in countries:
        cc = str(c.get("iso2") or "").upper().strip()
        qid = c.get("wikiDataId") or None
        lat = _parse_float(c.get("latitude"))
        lon = _parse_float(c.get("longitude"))
        name = str(c.get("name") or "").strip()
        sid = country_by_iso.get(cc) or (qid_to_sid.get(qid) if qid else None)
        method = "country_iso" if cc in country_by_iso else ("qid" if sid else "unmatched")
        stats[method] += 1
        place_rows.append((
            f"country:{c['id']}", "country", cc, None, name, c.get("native"),
            lat, lon, qid, None, None, sid, method,
            json.dumps(c.get("translations"), ensure_ascii=False) if c.get("translations") else None,
            now,
        ))
        if sid:
            add_translations(sid, name, c.get("translations"))

    # 2. States / Provinces
    for s in states:
        cc = str(s.get("country_code") or "").upper().strip()
        iso2_full = str(s.get("iso3166_2") or "").upper().strip()
        qid = s.get("wikiDataId") or None
        lat = _parse_float(s.get("latitude"))
        lon = _parse_float(s.get("longitude"))
        name = str(s.get("name") or "").strip()

        sid = None
        method = "unmatched"
        if iso2_full and iso2_full in iso2_to_sid:
            sid = iso2_to_sid[iso2_full]
            method = "iso3166_2"
        elif qid and qid in qid_to_sid:
            sid = qid_to_sid[qid]
            method = "qid"
        elif (cc, _norm_name(name)) in prov_by_cc_name:
            sid = prov_by_cc_name[(cc, _norm_name(name))]
            method = "prov_name"
        else:
            sid = spatial_match(lat, lon, cc, {"adm1"}, name)
            if sid:
                method = "spatial_pip"
        stats[method] += 1

        place_rows.append((
            f"state:{s['id']}", "province", cc, s.get("iso2"), name, s.get("native"),
            lat, lon, qid, iso2_full or None, s.get("fips_code") or None, sid, method,
            json.dumps(s.get("translations"), ensure_ascii=False) if s.get("translations") else None,
            now,
        ))
        if sid:
            add_translations(sid, name, s.get("translations"))

    # 3. Counties / Districts
    for co in counties:
        cc = str(co.get("country_code") or "").upper().strip()
        qid = co.get("wikiDataId") or None
        lat = _parse_float(co.get("latitude"))
        lon = _parse_float(co.get("longitude"))
        name = str(co.get("name") or "").strip()

        sid = None
        method = "unmatched"
        if qid and qid in qid_to_sid:
            sid = qid_to_sid[qid]
            method = "qid"
        else:
            sid = spatial_match(lat, lon, cc, {"adm2", "adm3", "adm4"}, name)
            if sid:
                method = "spatial_pip"
        stats[method] += 1

        place_rows.append((
            f"county:{co['id']}", "district", cc, co.get("state_code"), name, co.get("native"),
            lat, lon, qid, None, None, sid, method,
            json.dumps(co.get("translations"), ensure_ascii=False) if co.get("translations") else None,
            now,
        ))
        if sid:
            add_translations(sid, name, co.get("translations"))

    # 4. Cities (coordinates & country/state linkage)
    for c in csc:
        cc = str(c.get("iso2") or "").upper().strip()
        for s in c.get("states") or []:
            sc = s.get("iso2")
            for ci in s.get("cities") or []:
                lat = _parse_float(ci.get("latitude"))
                lon = _parse_float(ci.get("longitude"))
                name = str(ci.get("name") or "").strip()
                place_rows.append((
                    f"city:{ci['id']}", "city", cc, sc, name, None,
                    lat, lon, None, None, None, None, "catalog",
                    None, now,
                ))

    with conn:
        conn.executemany(
            """
            INSERT INTO dr5hn_places(
                dr5hn_uid, level, country_code, state_code, name, native_name,
                lat, lon, wd_qid, iso3166_2, fips_code, matched_stable_id,
                match_method, translations_json, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(dr5hn_uid) DO UPDATE SET
                matched_stable_id = COALESCE(excluded.matched_stable_id, dr5hn_places.matched_stable_id),
                match_method = excluded.match_method,
                lat = excluded.lat,
                lon = excluded.lon,
                translations_json = COALESCE(excluded.translations_json, dr5hn_places.translations_json),
                updated_at = excluded.updated_at
            """,
            place_rows,
        )
        conn.executemany(
            """
            INSERT INTO translations(
                stable_id, lang_code, source_code, name_value,
                script_valid, is_preferred, raw_tag, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(stable_id, lang_code, source_code, name_value) DO UPDATE SET
                script_valid = excluded.script_valid,
                is_preferred = excluded.is_preferred,
                raw_tag = excluded.raw_tag,
                updated_at = excluded.updated_at
            """,
            trans_rows,
        )
        conn.execute(
            "INSERT INTO pipeline_runs(stage, started_at, finished_at, details_json) VALUES ('ingest_dr5hn', ?, ?, ?)",
            (now, utc_now(), json.dumps({"places": len(place_rows), "translations": len(trans_rows), "stats": stats})),
        )

    print(f"Done! dr5hn_places={len(place_rows)}, translations(dr5hn)={len(trans_rows)}, match_stats={stats}")
    conn.close()


if __name__ == "__main__":
    main()
