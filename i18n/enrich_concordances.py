#!/usr/bin/env python3
"""
TerraBound Universal Multilingual Concordance & Authority Toolkit.

Config-driven tool for all languages in i18n/config.json:
  1. `cldr`       : Download/cache Unicode CLDR territory names (Admin-0) for every
                    configured language and merge into concordances_i18n.json.
  2. `enrich-ids` : Recover missing GeoNames (`gn:id`) and Wikidata (`wd:id`) IDs
                    for WOF/custom Schema 1 entities via:
                      - Offline GeoNames allCountries.txt (name + spatial centroid)
                      - Wikidata SPARQL P1566 batch lookup (gn:id -> wd:id)
                      - Wikidata wbsearchentities lookup (name + country, resumable)
                    Outputs a reusable, non-destructive concordance_enrichment.json.
  3. `query`      : Search and inspect multilingual translations, hierarchy paths,
                    and authority IDs across all generated language packs.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import sys
import time
from typing import Any

import requests
from shapely.geometry import shape

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from geojson_stream import features as geojson_features

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_CONCORDANCES = ROOT / "data/i18n_work/concordances_i18n.json"
DEFAULT_ENRICHMENT = ROOT / "data/i18n_work/concordance_enrichment.json"
DEFAULT_CLDR_CACHE = ROOT / "temp/cldr_cache"

CLDR_TERRITORIES_URL = (
    "https://raw.githubusercontent.com/unicode-org/cldr-json/main/"
    "cldr-json/cldr-localenames-full/main/{cldr_locale}/territories.json"
)
WIKIDATA_SPARQL_URL = "https://query.wikidata.org/sparql"
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"
HEADERS = {
    "User-Agent": "TerraBound-i18n-Toolkit/0.1.0 (https://github.com/TerraGroups/TerraBound)",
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

_ADMIN_SUFFIXES = (
    " special administrative region",
    " autonomous region",
    " autonomous prefecture",
    " autonomous county",
    " municipality",
    " governorate",
    " prefecture",
    " department",
    " province",
    " district",
    " county",
    " region",
    " parish",
    " borough",
    " shire",
    " council",
    " city",
    " state",
    "特别行政区",
    "自治区",
    "自治州",
    "自治县",
    "省",
    "市",
    "区",
    "县",
)

_LEVEL_TO_GEONAMES_CODES = {
    "adm0": {"PCLI", "PCLD", "PCLF", "PCL", "TERR"},
    "adm1": {"ADM1"},
    "adm2": {"ADM2", "ADM1"},
    "adm3": {"ADM2", "ADM3", "ADM4"},
    "adm4": {"ADM3", "ADM4", "ADM5"},
    "country": {"PCLI", "PCLD", "PCLF", "PCL", "TERR"},
    "province": {"ADM1"},
    "city": {"ADM2", "ADM1"},
    "district": {"ADM2", "ADM3", "ADM4"},
}

_COUNTRY_WIKI_LANGS: dict[str, list[str]] = {
    "FR": ["fr", "en"],
    "EC": ["es", "en"],
    "ES": ["es", "en"],
    "DE": ["de", "en"],
    "AT": ["de", "en"],
    "CH": ["de", "fr", "it", "en"],
    "LT": ["lt", "en"],
    "EG": ["ar", "en"],
    "LK": ["en", "si", "ta"],
    "RU": ["ru", "en"],
    "CN": ["zh", "en"],
    "JP": ["ja", "en"],
    "KR": ["ko", "en"],
}


def load_config(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize_name(text: str) -> list[str]:
    norm = " ".join(str(text or "").strip().lower().split())
    if not norm:
        return []
    variants = [norm]
    for suffix in _ADMIN_SUFFIXES:
        if norm.endswith(suffix) and len(norm) > len(suffix):
            trimmed = norm[: -len(suffix)].strip()
            if trimmed and trimmed not in variants:
                variants.append(trimmed)
    return variants


def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


# ---------------------------------------------------------------------------
# Subcommand 1: CLDR territory names (Admin-0) for all configured languages
# ---------------------------------------------------------------------------

CLDR_SUBDIVISIONS_URL = (
    "https://raw.githubusercontent.com/unicode-org/cldr-json/main/"
    "cldr-json/cldr-subdivisions-full/subdivisions/{cldr_locale}/{cldr_locale}.json"
)


def fetch_cldr_territories(cldr_locale: str, cache_dir: Path, refresh: bool = False) -> dict[str, str]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"territories_{cldr_locale}.json"
    if cache_file.is_file() and not refresh:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        url = CLDR_TERRITORIES_URL.format(cldr_locale=cldr_locale)
        resp = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=30)
        resp.raise_for_status()
        raw = resp.json()
        cache_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    main_block = raw.get("main", {})
    locale_block = next(iter(main_block.values()), {})
    return locale_block.get("localeDisplayNames", {}).get("territories", {})


def fetch_cldr_subdivisions(cldr_locale: str, cache_dir: Path, refresh: bool = False) -> dict[str, str]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"subdivisions_{cldr_locale}.json"
    if cache_file.is_file() and not refresh:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        url = CLDR_SUBDIVISIONS_URL.format(cldr_locale=cldr_locale)
        resp = requests.get(url, headers=HEADERS, proxies=PROXIES, timeout=30)
        if resp.status_code == 404:
            return {}
        resp.raise_for_status()
        raw = resp.json()
        cache_file.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    return raw.get("subdivisions", {}).get("localeDisplayNames", {}).get("subdivisions", {})


def cmd_cldr(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    languages = cfg.get("languages", [])
    concordances_db: dict[str, dict[str, dict]] = {}
    if args.output.is_file():
        concordances_db = json.loads(args.output.read_text(encoding="utf-8"))

    updated_countries = set()
    updated_subdivs = set()
    for lang in languages:
        code = lang["code"]
        cldr_locale = lang.get("cldr", code)
        try:
            territories = fetch_cldr_territories(cldr_locale, args.cache_dir, refresh=args.refresh)
        except Exception as exc:
            print(f"[CLDR] Failed for {code} ({cldr_locale}): {exc}", file=sys.stderr)
            continue
        matched = 0
        for iso_key, label in territories.items():
            # Keep canonical 2-letter ISO 3166-1 country codes (skip -alt-short/-alt-variant)
            if len(iso_key) == 2 and iso_key.isalpha() and iso_key.isupper() and label:
                country_sid = f"COUNTRY_{iso_key}"
                concordances_db.setdefault(country_sid, {})[code] = {
                    "value": label.strip(),
                    "source": "cldr",
                }
                updated_countries.add(country_sid)
                matched += 1
        sub_matched = 0
        try:
            subdivs = fetch_cldr_subdivisions(cldr_locale, args.cache_dir, refresh=args.refresh)
            for sub_key, label in subdivs.items():
                if len(sub_key) >= 4 and sub_key[:2].isalpha() and label:
                    iso_code = f"{sub_key[:2].upper()}-{sub_key[2:].upper()}"
                    iso_sid = f"ISO:{iso_code}"
                    concordances_db.setdefault(iso_sid, {})[code] = {
                        "value": label.strip(),
                        "source": "cldr",
                    }
                    updated_subdivs.add(iso_sid)
                    sub_matched += 1
        except Exception as exc:
            print(f"[CLDR Subdiv] Failed for {code} ({cldr_locale}): {exc}", file=sys.stderr)
        print(f"[CLDR] {code:6s} ({cldr_locale:10s}): {matched} territories, {sub_matched} subdivisions")

    save_json_atomic(args.output, concordances_db)
    print(f"Saved CLDR names ({len(updated_countries)} countries, {len(updated_subdivs)} subdivisions) into {args.output}")
    if getattr(args, "db", None) and args.db.is_file():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from db_manager import open_db, sync_config_to_db, upsert_translation, utc_now

        conn = open_db(args.db)
        try:
            _, lang_rules = sync_config_to_db(conn, args.config)
            now = utc_now()
            db_count = 0
            for key, entry in concordances_db.items():
                if key.startswith("COUNTRY_"):
                    sids = [key] if conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (key,)).fetchone() else []
                elif key.startswith("ISO:"):
                    iso_val = key[4:].upper()
                    sids = [r["stable_id"] for r in conn.execute("SELECT stable_id FROM entity_identifiers WHERE id_type IN ('iso3166_1_a2','iso3166_2') AND id_value = ?", (iso_val,))]
                else:
                    continue
                for sid in sids:
                    for lc, vo in entry.items():
                        if isinstance(vo, dict) and vo.get("source") == "cldr" and lc in lang_rules:
                            upsert_translation(conn, sid, lc, "cldr", vo["value"], lang_rules, now)
                            db_count += 1
            conn.commit()
            print(f"[DB] Upserted {db_count:,} CLDR translations into {args.db}")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Subcommand 2: Enrich missing gn:id & wd:id concordances
# ---------------------------------------------------------------------------

def _collect_entities_with_centroids(
    input_path: Path, need_centroids: bool = False
) -> dict[str, dict[str, Any]]:
    entities: dict[str, dict[str, Any]] = {}
    for feat in geojson_features(input_path):
        props = feat.get("properties") or {}
        country_obj = props.get("adm0") or {}
        country_code = str(country_obj.get("code", "")).upper().strip()
        prov_obj = props.get("adm1") or {}
        prov_en = str((prov_obj.get("name") or {}).get("en") or "").strip()

        centroid = None
        if need_centroids and feat.get("geometry"):
            try:
                pt = shape(feat["geometry"]).representative_point()
                centroid = (pt.x, pt.y)
            except Exception:
                centroid = None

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
            name_obj = unit.get("name") or {}
            names_map = unit.get("names") or {}
            if sid == props.get("stable_id") and props.get("names"):
                names_map = props["names"]
            candidates = []
            for v in (
                name_obj.get("local"),
                names_map.get("local"),
                name_obj.get("en"),
                name_obj.get("zh"),
                names_map.get("en"),
            ):
                s_val = str(v or "").strip()
                if s_val and s_val != "Unknown" and s_val not in candidates:
                    candidates.append(s_val)
            entities[sid] = {
                "stable_id": sid,
                "level": level,
                "country": country_code,
                "province_en": prov_en if level in ("adm2", "adm3", "adm4") else "",
                "names": candidates,
                "wd": conc.get("wd") if isinstance(conc.get("wd"), str) and conc.get("wd", "").startswith("Q") else None,
                "gn": str(conc["gn"]).strip() if conc.get("gn") is not None and str(conc["gn"]).strip().isdigit() else None,
                "centroid": centroid if sid == props.get("stable_id") else None,
            }
    return entities


def _match_offline_geonames(
    entities: dict[str, dict[str, Any]],
    enrichment_db: dict[str, dict[str, Any]],
    geonames_all_path: Path,
    max_distance_km: float,
) -> int:
    """Match entities missing gn:id against GeoNames allCountries.txt (feature_class == 'A')."""
    needed_countries = {
        e["country"]
        for sid, e in entities.items()
        if not (e["gn"] or (enrichment_db.get(sid) or {}).get("gn")) and e["country"]
    }
    if not needed_countries:
        return 0

    by_name: dict[tuple[str, str, str], list[tuple[str, float, float]]] = {}
    by_country_level: dict[tuple[str, str], list[tuple[str, float, float, str]]] = {}

    print(f"[GeoNames] Scanning {geonames_all_path} for {len(needed_countries)} countries...")
    with geonames_all_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\r\n").split("\t")
            if len(parts) < 15:
                continue
            if parts[6] != "A":
                continue
            fcode = parts[7]
            country = parts[8].upper().strip()
            if country not in needed_countries:
                continue
            gn_id = parts[0].strip()
            try:
                lat = float(parts[4])
                lon = float(parts[5])
            except ValueError:
                continue
            name_cands = [parts[1], parts[2]]
            if parts[3]:
                name_cands.extend(parts[3].split(",")[:10])
            for level, allowed_fcodes in _LEVEL_TO_GEONAMES_CODES.items():
                if fcode not in allowed_fcodes:
                    continue
                by_country_level.setdefault((country, level), []).append((gn_id, lon, lat, parts[1]))
                for cand in name_cands:
                    for norm in normalize_name(cand):
                        by_name.setdefault((country, level, norm), []).append((gn_id, lon, lat))

    matched = 0
    for sid, ent in entities.items():
        if ent["gn"] or (enrichment_db.get(sid) or {}).get("gn"):
            continue
        country = ent["country"]
        level = ent["level"]
        centroid = ent["centroid"]

        # 1. Normalized name match (disambiguated by centroid distance when available)
        hit_gn = None
        method = None
        for cand in ent["names"]:
            for norm in normalize_name(cand):
                options = by_name.get((country, level, norm))
                if not options:
                    continue
                if centroid is None:
                    hit_gn = options[0][0]
                    method = "geonames_offline_name"
                    break
                best_opt = min(options, key=lambda o: haversine_km(centroid[0], centroid[1], o[1], o[2]))
                if haversine_km(centroid[0], centroid[1], best_opt[1], best_opt[2]) <= 150.0:
                    hit_gn = best_opt[0]
                    method = "geonames_offline_name"
                    break
            if hit_gn:
                break

        # 2. Spatial nearest-neighbor fallback for subnational districts/communes
        if not hit_gn and centroid is not None and level in ("adm3", "adm4", "district"):
            pool = by_country_level.get((country, level), [])
            best_gn, best_dist, best_name = None, max_distance_km, None
            for gn_id, lon, lat, g_name in pool:
                if abs(lon - centroid[0]) > 2.0 or abs(lat - centroid[1]) > 2.0:
                    continue
                d = haversine_km(centroid[0], centroid[1], lon, lat)
                if d < best_dist:
                    best_dist = d
                    best_gn = gn_id
                    best_name = g_name
            if best_gn:
                hit_gn = best_gn
                method = "geonames_offline_spatial"
                if best_name and not ent["names"]:
                    ent["names"].append(best_name)

        if hit_gn:
            rec = enrichment_db.setdefault(sid, {})
            rec["gn"] = int(hit_gn)
            rec["gn_match"] = method
            if ent["names"] and not rec.get("gn_name"):
                rec["gn_name"] = ent["names"][0]
            matched += 1
    print(f"[GeoNames] Recovered gn:id for {matched:,} entities.")
    return matched


def _resolve_countries_sparql(
    entities: dict[str, dict[str, Any]],
    enrichment_db: dict[str, dict[str, Any]],
    output_path: Path,
) -> int:
    """Resolve wd:id, gn:id (P1566), and iso3 (P298) for all Admin-0 countries via P297."""
    iso_to_sid = {
        ent["country"]: sid
        for sid, ent in entities.items()
        if ent["level"] in ("adm0", "country") and len(ent["country"]) == 2
    }
    if not iso_to_sid:
        return 0
    values = " ".join(f'"{iso}"' for iso in sorted(iso_to_sid))
    query = (
        "SELECT ?item ?iso ?iso3 ?gn WHERE { "
        f"VALUES ?iso {{ {values} }} "
        "?item wdt:P297 ?iso . "
        "OPTIONAL { ?item wdt:P298 ?iso3 . } "
        "OPTIONAL { ?item wdt:P1566 ?gn . } "
        "}"
    )
    recovered = 0
    for attempt in range(3):
        try:
            resp = requests.get(
                WIKIDATA_SPARQL_URL,
                params={"query": query, "format": "json"},
                headers=HEADERS,
                proxies=PROXIES,
                timeout=60,
            )
            resp.raise_for_status()
            for row in resp.json().get("results", {}).get("bindings", []):
                iso = row["iso"]["value"].upper()
                sid = iso_to_sid.get(iso)
                if not sid:
                    continue
                qid = row["item"]["value"].rsplit("/", 1)[-1]
                rec = enrichment_db.setdefault(sid, {})
                if qid.startswith("Q") and not rec.get("wd"):
                    rec["wd"] = qid
                    rec["wd_match"] = "wikidata_p297"
                    recovered += 1
                if "iso3" in row and not rec.get("iso3"):
                    rec["iso3"] = row["iso3"]["value"].upper()
                if "gn" in row and row["gn"]["value"].isdigit() and not rec.get("gn"):
                    rec["gn"] = int(row["gn"]["value"])
                    rec["gn_match"] = "wikidata_p297_p1566"
            break
        except Exception as exc:
            if attempt == 2:
                print(f"[Wikidata P297] Country lookup failed: {exc}", file=sys.stderr)
            time.sleep(2 * (attempt + 1))
    save_json_atomic(output_path, enrichment_db)
    print(f"[Wikidata P297] Enriched {recovered} countries with wd/gn/iso3.")
    return recovered


def _resolve_wd_from_gn_sparql(
    entities: dict[str, dict[str, Any]],
    enrichment_db: dict[str, dict[str, Any]],
    output_path: Path,
    batch_size: int = 250,
) -> int:
    """Batch-resolve Wikidata QIDs from GeoNames IDs via SPARQL wdt:P1566."""
    gn_to_sids: dict[str, list[str]] = {}
    for sid, ent in entities.items():
        enr = enrichment_db.get(sid) or {}
        if ent["wd"] or enr.get("wd"):
            continue
        gn = ent["gn"] or (str(enr["gn"]) if enr.get("gn") is not None else None)
        if gn:
            gn_to_sids.setdefault(str(gn), []).append(sid)

    gn_list = sorted(gn_to_sids)
    if not gn_list:
        return 0
    print(f"[Wikidata P1566] Resolving wd:id for {len(gn_list):,} GeoNames IDs in batches of {batch_size}...")
    recovered = 0
    for i in range(0, len(gn_list), batch_size):
        batch = gn_list[i : i + batch_size]
        values = " ".join(f'"{g}"' for g in batch)
        query = f"SELECT ?item ?gn WHERE {{ VALUES ?gn {{ {values} }} ?item wdt:P1566 ?gn . }}"
        for attempt in range(3):
            try:
                resp = requests.get(
                    WIKIDATA_SPARQL_URL,
                    params={"query": query, "format": "json"},
                    headers=HEADERS,
                    proxies=PROXIES,
                    timeout=60,
                )
                if resp.status_code == 429:
                    time.sleep(5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                bindings = resp.json().get("results", {}).get("bindings", [])
                for row in bindings:
                    uri = row["item"]["value"]
                    qid = uri.rsplit("/", 1)[-1]
                    gn_val = row["gn"]["value"]
                    if qid.startswith("Q") and gn_val in gn_to_sids:
                        for sid in gn_to_sids[gn_val]:
                            rec = enrichment_db.setdefault(sid, {})
                            if not rec.get("wd"):
                                rec["wd"] = qid
                                rec["wd_match"] = "wikidata_p1566"
                                recovered += 1
                break
            except Exception as exc:
                if attempt == 2:
                    print(f"[Wikidata P1566] Batch {i} failed: {exc}", file=sys.stderr)
                time.sleep(2 * (attempt + 1))
        if (i // batch_size + 1) % 10 == 0:
            save_json_atomic(output_path, enrichment_db)
            print(f"[Wikidata P1566] Progress {min(i + batch_size, len(gn_list))}/{len(gn_list)}, recovered={recovered}")
        time.sleep(0.4)
    save_json_atomic(output_path, enrichment_db)
    print(f"[Wikidata P1566] Total recovered wd:id: {recovered:,}")
    return recovered


def _search_wikidata_missing(
    entities: dict[str, dict[str, Any]],
    enrichment_db: dict[str, dict[str, Any]],
    output_path: Path,
    countries: set[str] | None = None,
    levels: set[str] | None = None,
    limit: int = 0,
) -> int:
    """Resumable wbsearchentities lookup for entities still missing wd:id."""
    targets = []
    for sid, ent in entities.items():
        enr = enrichment_db.get(sid) or {}
        if ent["wd"] or enr.get("wd") or enr.get("wd_searched"):
            continue
        if countries and ent["country"] not in countries:
            continue
        if levels and ent["level"] not in levels:
            continue
        if not ent["names"]:
            continue
        targets.append((sid, ent))
    if limit > 0:
        targets = targets[:limit]
    if not targets:
        return 0

    print(f"[Wikidata Search] Searching {len(targets):,} entities missing wd:id...")
    recovered = 0
    geo_hints = (
        "county", "district", "municipality", "province", "state", "region",
        "prefecture", "department", "commune", "city", "shire", "parish",
        "local government", "administrative", "borough", "territory", "emirate",
        "divisional secretariat", "eldership", "seniūnija", "parroquia", "canton",
        "markaz", "مركز", "بلدية",
    )
    for idx, (sid, ent) in enumerate(targets, 1):
        primary = ent["names"][0]
        query = f"{primary} {ent['province_en']}".strip() if ent["province_en"] else primary
        rec = enrichment_db.setdefault(sid, {})
        search_langs = _COUNTRY_WIKI_LANGS.get(ent["country"], ["en"])
        try:
            chosen = None
            for search_lang in search_langs:
                for q_text in ([query, primary] if query != primary else [primary]):
                    resp = requests.get(
                        WIKIDATA_API_URL,
                        params={
                            "action": "wbsearchentities",
                            "search": q_text,
                            "language": search_lang,
                            "uselang": "en",
                            "limit": 5,
                            "format": "json",
                        },
                        headers=HEADERS,
                        proxies=PROXIES,
                        timeout=20,
                    )
                    resp.raise_for_status()
                    hits = resp.json().get("search", [])
                    for h in hits:
                        desc = str(h.get("description", "")).lower()
                        if any(hint in desc for hint in geo_hints):
                            chosen = h["id"]
                            break
                    if chosen:
                        break
                if chosen:
                    break
            if chosen:
                rec["wd"] = chosen
                rec["wd_match"] = "wikidata_search"
                recovered += 1
            rec["wd_searched"] = True
        except Exception as exc:
            print(f"[Wikidata Search] {sid} ({query}) failed: {exc}", file=sys.stderr)
        if idx % 50 == 0:
            save_json_atomic(output_path, enrichment_db)
            print(f"[Wikidata Search] Progress {idx}/{len(targets)}, recovered={recovered}")
        time.sleep(0.15)
    save_json_atomic(output_path, enrichment_db)
    print(f"[Wikidata Search] Total recovered wd:id: {recovered:,}")
    return recovered


def _print_coverage_summary(
    entities: dict[str, dict[str, Any]], enrichment_db: dict[str, dict[str, Any]]
) -> None:
    stats = {lvl: Counter() for lvl in ("adm0", "adm1", "adm2", "adm3", "adm4")}
    for sid, ent in entities.items():
        enr = enrichment_db.get(sid) or {}
        c = stats[ent["level"]]
        c["total"] += 1
        has_wd = bool(ent["wd"] or enr.get("wd"))
        has_gn = bool(ent["gn"] or enr.get("gn"))
        if has_wd:
            c["has_wd"] += 1
        if has_gn:
            c["has_gn"] += 1
        if has_wd or has_gn:
            c["has_any"] += 1
    print("=== Concordance ID Coverage ===")
    for lvl, c in stats.items():
        tot = c["total"] or 1
        print(
            f"  {lvl:8s}: total={c['total']:6d} | wd={c['has_wd']:6d} | gn={c['has_gn']:6d} | "
            f"any={c['has_any']:6d} ({100.0 * c['has_any'] / tot:5.1f}%)"
        )


def cmd_enrich_ids(args: argparse.Namespace) -> None:
    enrichment_db: dict[str, dict[str, Any]] = {}
    if args.output.is_file():
        enrichment_db = json.loads(args.output.read_text(encoding="utf-8"))

    need_centroids = bool(args.geonames_all)
    print(f"Loading entities from {args.input} (centroids={need_centroids})...")
    entities = _collect_entities_with_centroids(args.input, need_centroids=need_centroids)
    _print_coverage_summary(entities, enrichment_db)

    if args.resolve_countries:
        _resolve_countries_sparql(entities, enrichment_db, args.output)

    if args.geonames_all:
        _match_offline_geonames(entities, enrichment_db, args.geonames_all, args.max_distance_km)
        save_json_atomic(args.output, enrichment_db)

    if args.resolve_wd_from_gn:
        _resolve_wd_from_gn_sparql(entities, enrichment_db, args.output)

    if args.search_wikidata:
        countries = {c.strip().upper() for c in args.countries.split(",") if c.strip()} if args.countries else None
        levels = {l.strip().lower() for l in args.levels.split(",") if l.strip()} if args.levels else None
        _search_wikidata_missing(entities, enrichment_db, args.output, countries, levels, args.limit)

    save_json_atomic(args.output, enrichment_db)
    _print_coverage_summary(entities, enrichment_db)
    print(f"Saved concordance enrichment map ({len(enrichment_db):,} entries) to {args.output}")
    if getattr(args, "db", None) and args.db.is_file():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from db_manager import open_db, sync_config_to_db, upsert_identifier, upsert_translation, utc_now

        conn = open_db(args.db)
        try:
            _, lang_rules = sync_config_to_db(conn, args.config)
            now = utc_now()
            db_upserts = 0
            for sid, rec in enrichment_db.items():
                row = conn.execute("SELECT en_default FROM entities WHERE stable_id = ?", (sid,)).fetchone()
                if not isinstance(rec, dict) or not row:
                    continue
                if rec.get("wd"):
                    upsert_identifier(conn, sid, "wd", rec["wd"], rec.get("wd_match") or "wikidata_enrichment")
                    db_upserts += 1
                if rec.get("gn") is not None:
                    upsert_identifier(conn, sid, "gn", str(rec["gn"]), rec.get("gn_match") or "geonames_enrichment")
                    db_upserts += 1
                    if rec.get("gn_name") and (not row["en_default"] or row["en_default"] == "Unknown"):
                        upsert_translation(conn, sid, "en", "geonames", str(rec["gn_name"]), lang_rules, now)
                if rec.get("iso3"):
                    upsert_identifier(conn, sid, "iso3166_1_a3", str(rec["iso3"]).upper(), "wikidata_p298")
                    db_upserts += 1
            conn.commit()
            print(f"[DB] Upserted {db_upserts:,} identifiers into {args.db}")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Subcommand 3: Universal multilingual place-name query tool
# ---------------------------------------------------------------------------

def _extract_node_name(node: Any) -> str:
    return node["name"] if isinstance(node, dict) else str(node)


def _extract_node_ids(node: Any) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    return {k: node[k] for k in ("iso", "iso3", "code_scheme", "code", "wd", "gn") if k in node}


def _flatten_pack_countries(pack: dict) -> tuple[dict[str, str], dict[str, str], dict[str, dict[str, Any]]]:
    names: dict[str, str] = {}
    paths: dict[str, str] = {}
    ids_map: dict[str, dict[str, Any]] = {}

    def _walk(node_map: dict, prefix: str) -> None:
        for sid, obj in node_map.items():
            names[sid] = _extract_node_name(obj)
            cur_path = f"{prefix} -> {sid}" if prefix else sid
            paths[sid] = cur_path
            ids_map[sid] = _extract_node_ids(obj)
            if isinstance(obj, dict):
                for child_key in ("adm1", "adm2", "adm3", "adm4", "provinces", "cities", "districts"):
                    children = obj.get(child_key)
                    if isinstance(children, dict):
                        _walk(children, cur_path)

    root_map = pack.get("adm0") or pack.get("countries") or {}
    if isinstance(root_map, dict):
        _walk(root_map, "")
    return names, paths, ids_map


def cmd_query(args: argparse.Namespace) -> None:
    cfg = load_config(args.config)
    all_langs = [item["code"] for item in cfg.get("languages", [])]
    langs = [l.strip() for l in args.langs.split(",") if l.strip()] if args.langs else all_langs

    packs_dir = Path(args.packs_dir)
    loaded: dict[str, dict[str, str]] = {}
    fallbacks: dict[str, dict[str, str]] = {}
    paths: dict[str, str] = {}
    ids_map: dict[str, dict[str, Any]] = {}
    for lang in langs:
        pack_file = packs_dir / f"{lang}.json"
        if not pack_file.is_file():
            continue
        pack = json.loads(pack_file.read_text(encoding="utf-8"))
        flat, p, im = _flatten_pack_countries(pack)
        loaded[lang] = flat
        fallbacks[lang] = pack.get("fallback_langs") or {}
        if not paths:
            paths = p
            ids_map = im

    enrichment_db = (
        json.loads(args.enrichment.read_text(encoding="utf-8"))
        if args.enrichment and args.enrichment.is_file()
        else {}
    )

    matched_ids: list[str] = []
    if args.id:
        matched_ids = [args.id]
    elif args.name:
        needle = args.name.strip().lower()
        seen = set()
        for lang, flat in loaded.items():
            for sid, label in flat.items():
                if sid in seen:
                    continue
                if args.country and not paths.get(sid, "").startswith(f"COUNTRY_{args.country.upper()}"):
                    continue
                if needle in label.lower():
                    seen.add(sid)
                    matched_ids.append(sid)
                    if len(matched_ids) >= args.limit:
                        break
            if len(matched_ids) >= args.limit:
                break
    else:
        raise ValueError("Provide --id or --name for query")

    results = []
    for sid in matched_ids:
        translations = {}
        for lang in langs:
            if lang in loaded and sid in loaded[lang]:
                fb = fallbacks[lang].get(sid)
                translations[lang] = f"{loaded[lang][sid]} (fallback:{fb})" if fb else loaded[lang][sid]
        results.append(
            {
                "stable_id": sid,
                "hierarchy": paths.get(sid, ""),
                "identifiers": ids_map.get(sid) or enrichment_db.get(sid) or {},
                "translations": translations,
            }
        )
    print(json.dumps(results, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_cldr = sub.add_parser("cldr", help="Fetch/cache Unicode CLDR territory names for all configured languages")
    p_cldr.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p_cldr.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db")
    p_cldr.add_argument("--output", type=Path, default=DEFAULT_CONCORDANCES)
    p_cldr.add_argument("--cache-dir", type=Path, default=DEFAULT_CLDR_CACHE)
    p_cldr.add_argument("--refresh", action="store_true")
    p_cldr.set_defaults(func=cmd_cldr)

    p_enr = sub.add_parser("enrich-ids", help="Recover missing gn:id and wd:id for Schema 1 entities")
    p_enr.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db")
    p_enr.add_argument("--input", type=Path, required=True, help="Schema 1 GeoJSON (e.g. temp/stitched_global_latest.geojson)")
    p_enr.add_argument("--output", type=Path, default=DEFAULT_ENRICHMENT)
    p_enr.add_argument("--geonames-all", type=Path, help="Offline GeoNames allCountries.txt for fast name + spatial gn:id recovery")
    p_enr.add_argument("--max-distance-km", type=float, default=50.0, help="Max centroid distance for GeoNames spatial fallback")
    p_enr.add_argument("--resolve-countries", action="store_true", help="Resolve wd/gn/iso3 for all Admin-0 countries via Wikidata SPARQL P297")
    p_enr.add_argument("--resolve-wd-from-gn", action="store_true", help="Batch-resolve wd:id from gn:id via Wikidata SPARQL P1566")
    p_enr.add_argument("--search-wikidata", action="store_true", help="Search Wikidata for remaining entities without wd:id")
    p_enr.add_argument("--countries", help="Optional comma-separated ISO2 country filter for --search-wikidata")
    p_enr.add_argument("--levels", help="Optional comma-separated level filter (country,province,city,district)")
    p_enr.add_argument("--limit", type=int, default=0, help="Optional max entities to search in one run (0 = unlimited)")
    p_enr.set_defaults(func=cmd_enrich_ids)

    p_q = sub.add_parser("query", help="Query multilingual translations across generated language packs")
    p_q.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    p_q.add_argument("--packs-dir", type=Path, default=ROOT / "data/i18n")
    p_q.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    p_q.add_argument("--id", help="Exact stable_id (e.g. COUNTRY_JP, CN_110118, wof_85681545)")
    p_q.add_argument("--name", help="Substring search across translations")
    p_q.add_argument("--country", help="Filter by ISO2 country code (e.g. AU, JP, CN)")
    p_q.add_argument("--langs", help="Comma-separated language codes (default: all configured)")
    p_q.add_argument("--limit", type=int, default=10)
    p_q.set_defaults(func=cmd_query)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
