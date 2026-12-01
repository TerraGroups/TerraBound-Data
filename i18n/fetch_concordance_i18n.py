#!/usr/bin/env python3
"""
TerraBound Authority i18n Fetcher:
Resolves missing multilingual labels for WOF entities using external authority sources in priority order:
  1. Local offline GeoNames alternateNamesV2.txt (by gn:id)
  2. Wikidata API wbgetentities (by wd:id)
  3. GeoNames REST API (by gn:id, requires GEONAMES_USERNAME)

Outputs: data/i18n_work/concordances_i18n.json
"""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import sys
import time
import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from geojson_stream import features as geojson_features
from transliterator import (
    has_untranslated_foreign_admin_prefix,
    normalize_core_place_name,
    normalize_zh_simplified as _normalize_zh_simplified,
    normalize_zhhk_traditional as _normalize_zhhk_traditional,
)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
GEONAMES_API = "https://api.geonames.org/getJSON"
HEADERS = {"User-Agent": "TerraBound-ETL/0.1.0 (https://github.com/TerraGroups/TerraBound)"}
PROXIES = {
    k: v
    for k, v in (
        ("http", os.environ.get("HTTP_PROXY")),
        ("https", os.environ.get("HTTPS_PROXY")),
    )
    if v
}


def load_config(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def collect_concordances(
    stitched_path: Path | None,
    enrichment_path: Path | None = None,
    db_path: Path | None = None,
    countries: set[str] | None = None,
) -> tuple[list[str], list[str]]:
    qids, gn_ids = set(), set()
    if stitched_path and Path(stitched_path).is_file():
        for feature in geojson_features(stitched_path):
            props = feature.get("properties", {})
            adm0 = props.get("adm0") if isinstance(props.get("adm0"), dict) else {}
            cc = str(adm0.get("code") or props.get("country_code") or "").strip().upper()
            if countries and cc and cc not in countries:
                continue
            sources = [props.get("concordances") or {}]
            for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
                unit = props.get(level)
                if isinstance(unit, dict) and isinstance(unit.get("concordances"), dict):
                    sources.append(unit["concordances"])
            for conc in sources:
                wd = conc.get("wd")
                if isinstance(wd, str) and wd.strip().startswith("Q"):
                    qids.add(wd.strip())
                gn = conc.get("gn")
                if gn is not None and str(gn).strip().isdigit():
                    gn_ids.add(str(gn).strip())
    if enrichment_path and Path(enrichment_path).is_file() and not countries:
        enr_db = json.loads(Path(enrichment_path).read_text(encoding="utf-8"))
        for enr in enr_db.values():
            if not isinstance(enr, dict):
                continue
            wd = enr.get("wd")
            if isinstance(wd, str) and wd.strip().startswith("Q"):
                qids.add(wd.strip())
            gn = enr.get("gn")
            if gn is not None and str(gn).strip().isdigit():
                gn_ids.add(str(gn).strip())
    if db_path and Path(db_path).is_file():
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        try:
            if countries:
                placeholders = ",".join("?" for _ in countries)
                rows = conn.execute(
                    f"""
                    SELECT ei.id_type, ei.id_value
                    FROM entity_identifiers ei
                    JOIN entities e ON e.stable_id = ei.stable_id
                    WHERE ei.id_type IN ('wd', 'gn')
                      AND e.country_code IN ({placeholders})
                    """,
                    sorted(countries),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id_type, id_value FROM entity_identifiers WHERE id_type IN ('wd', 'gn')"
                ).fetchall()
            for id_type, id_val in rows:
                val = str(id_val or "").strip()
                if id_type == "wd" and val.startswith("Q"):
                    qids.add(val)
                elif id_type == "gn" and val.isdigit():
                    gn_ids.add(val)
        finally:
            conn.close()
    return sorted(qids), sorted(gn_ids)


def load_geonames_alternate_names(
    alt_path: Path, target_gn_ids: set[str], languages: list[dict]
) -> dict[str, dict[str, dict]]:
    """Parse offline GeoNames alternateNamesV2.txt for target GeoNames IDs."""
    iso_to_locale: dict[str, tuple[str, int]] = {}
    for lang in languages:
        code = lang["code"]
        for rank, tag in enumerate(lang.get("geonames", [code])):
            iso_to_locale[tag.lower()] = (code, rank)

    best: dict[str, dict[str, tuple[int, int, str]]] = {}
    with alt_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parts = line.rstrip("\r\n").split("\t")
            if len(parts) < 5:
                continue
            gn_id = parts[1].strip()
            if gn_id not in target_gn_ids:
                continue
            iso_lang = parts[2].strip().lower()
            alt_name = parts[3].strip()
            if not alt_name or iso_lang not in iso_to_locale:
                continue
            is_historic = len(parts) > 7 and parts[7].strip() == "1"
            if is_historic:
                continue
            is_preferred = 0 if parts[4].strip() == "1" else 1
            locale, rank = iso_to_locale[iso_lang]
            score = (is_preferred, rank)
            entity_map = best.setdefault(gn_id, {})
            prev = entity_map.get(locale)
            if prev is None or score < (prev[0], prev[1]):
                entity_map[locale] = (is_preferred, rank, alt_name)

    return {
        gn_id: {
            locale: {
                "value": _normalize_zh_simplified(val) if locale == "zh" else (_normalize_zhhk_traditional(val) if locale == "zh-hk" else val),
                "source": "geonames",
            }
            for locale, (_, _, val) in langs.items()
        }
        for gn_id, langs in best.items()
    }


def _first_claim_str(claims: dict, prop: str) -> str | None:
    for stmt in claims.get(prop, []):
        if stmt.get("rank") == "deprecated":
            continue
        dv = stmt.get("mainsnak", {}).get("datavalue", {})
        val = dv.get("value")
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _claim_entity_ids(claims: dict, prop: str) -> list[str]:
    out: list[str] = []
    for stmt in claims.get(prop, []):
        if stmt.get("rank") == "deprecated":
            continue
        dv = stmt.get("mainsnak", {}).get("datavalue", {})
        val = dv.get("value")
        qid = val.get("id") if isinstance(val, dict) else None
        if isinstance(qid, str) and qid.startswith("Q") and qid not in out:
            out.append(qid)
    return out


_LOCALE_TO_WIKI = {
    "zh": "zhwiki",
    "en": "enwiki",
    "ja": "jawiki",
    "ko": "kowiki",
    "fr": "frwiki",
    "es": "eswiki",
    "de": "dewiki",
    "ru": "ruwiki",
    "ar": "arwiki",
}
_RE_WIKI_DISAMBIG = re.compile(r"\s*[（(][^（）()]+[）)]$")


_THREAD_LOCAL = __import__("threading").local()


def _wd_session() -> requests.Session:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(HEADERS)
        if PROXIES:
            sess.proxies.update(PROXIES)
        _THREAD_LOCAL.session = sess
    return sess


def fetch_wikidata_batch(batch_qids: list[str], languages: list[dict]) -> dict[str, dict]:
    wd_tags = ["mul"]
    wiki_sites = []
    for lang in languages:
        for tag in lang.get("wikidata", [lang["code"]]):
            if tag not in wd_tags:
                wd_tags.append(tag)
        wk = lang.get("wiki") or _LOCALE_TO_WIKI.get(lang["code"])
        if wk and wk not in wiki_sites:
            wiki_sites.append(wk)
    params = {
        "action": "wbgetentities",
        "ids": "|".join(batch_qids),
        "props": "labels|claims|sitelinks",
        "languages": "|".join(wd_tags),
        "sitefilter": "|".join(wiki_sites),
        "format": "json",
    }
    sess = _wd_session()
    for attempt in range(1, 4):
        try:
            r = sess.get(WIKIDATA_API, params=params, timeout=20)
            if r.status_code == 200:
                data = r.json()
                results = {}
                for qid, ent in data.get("entities", {}).items():
                    labels = ent.get("labels", {})
                    sitelinks = ent.get("sitelinks", {})
                    mapped: dict = {"_sitelinks_checked": True, "_seat_checked": True}
                    raw_en_label = (labels.get("en") or {}).get("value", "")
                    for lang in languages:
                        code = lang["code"]
                        for tag in lang.get("wikidata", [code]):
                            val = labels.get(tag, {}).get("value")
                            if val:
                                if code == "en" and has_untranslated_foreign_admin_prefix(val):
                                    continue
                                if code == "zh":
                                    val = _normalize_zh_simplified(val)
                                mapped[code] = {"value": val, "source": "wikidata"}
                                break
                        if code not in mapped:
                            wk = lang.get("wiki") or _LOCALE_TO_WIKI.get(code)
                            title = (sitelinks.get(wk) or {}).get("title", "") if wk else ""
                            if title and ":" not in title:
                                clean_title = _RE_WIKI_DISAMBIG.sub("", title).strip()
                                if clean_title:
                                    if code == "en" and has_untranslated_foreign_admin_prefix(clean_title):
                                        continue
                                    if code == "zh":
                                        clean_title = _normalize_zh_simplified(clean_title)
                                    mapped[code] = {"value": clean_title, "source": "wikidata_sitelink"}
                    if "en" not in mapped:
                        for fb_tag in ("mul", "fr", "es", "de"):
                            fb_val = (labels.get(fb_tag) or {}).get("value", "").strip()
                            if fb_val and any("a" <= c.lower() <= "z" for c in fb_val) and not has_untranslated_foreign_admin_prefix(fb_val):
                                mapped["en"] = {"value": fb_val, "source": "wikidata"}
                                break
                    claims = ent.get("claims", {})
                    extracted_claims: dict = {}
                    gn_raw = _first_claim_str(claims, "P1566")
                    if gn_raw and gn_raw.isdigit():
                        extracted_claims["gn"] = int(gn_raw)
                    iso2 = _first_claim_str(claims, "P300") or _first_claim_str(claims, "P297")
                    if iso2:
                        extracted_claims["iso"] = iso2
                    iso3 = _first_claim_str(claims, "P298")
                    if iso3:
                        extracted_claims["iso3"] = iso3
                    # Record P36 (capital/seat) and P138 (named after) QIDs + core stem for eponymous-seat inheritance
                    related = _claim_entity_ids(claims, "P36") + [
                        q for q in _claim_entity_ids(claims, "P138") if q not in _claim_entity_ids(claims, "P36")
                    ]
                    if related:
                        extracted_claims["seat_qids"] = related[:3]
                    if raw_en_label:
                        extracted_claims["en_raw"] = raw_en_label
                    if extracted_claims:
                        mapped["_claims"] = extracted_claims
                    results[qid] = mapped
                return results
            time.sleep(1 * attempt)
        except Exception:
            time.sleep(1.5 * attempt)
    return {}


def fetch_geonames_api_one(gn_id: str, username: str, languages: list[dict]) -> dict[str, dict]:
    iso_to_locale: dict[str, tuple[str, int]] = {}
    for lang in languages:
        code = lang["code"]
        for rank, tag in enumerate(lang.get("geonames", [code])):
            iso_to_locale[tag.lower()] = (code, rank)
    try:
        r = requests.get(
            GEONAMES_API,
            params={"geonameId": gn_id, "username": username},
            headers=HEADERS,
            proxies=PROXIES,
            timeout=15,
        )
        if r.status_code != 200:
            return {}
        data = r.json()
        best: dict[str, tuple[int, int, str]] = {}
        for item in data.get("alternateNames", []):
            iso_lang = str(item.get("lang", "")).strip().lower()
            name = str(item.get("name", "")).strip()
            if not name or iso_lang not in iso_to_locale or item.get("isHistoric"):
                continue
            is_pref = 0 if item.get("isPreferredName") else 1
            locale, rank = iso_to_locale[iso_lang]
            prev = best.get(locale)
            if prev is None or (is_pref, rank) < (prev[0], prev[1]):
                best[locale] = (is_pref, rank, name)
        return {
            locale: {"value": val, "source": "geonames"}
            for locale, (_, _, val) in best.items()
        }
    except Exception:
        return {}


def inherit_eponymous_seat_translations(
    concordances_db: dict[str, dict],
    target_qids: list[str],
    languages: list[dict],
    qid_fallback_names: dict[str, list[str]] | None = None,
    fetch_fn=fetch_wikidata_batch,
    max_workers: int = 8,
) -> int:
    """Backfill missing translations on administrative-shell QIDs from eponymous P36/P138 seat QIDs."""
    lang_codes = [l["code"] for l in languages if l["code"] != "en"]
    missing_seat_qids: set[str] = set()
    candidate_admin_qids: list[str] = []

    for qid in target_qids:
        entry = concordances_db.get(qid)
        if not isinstance(entry, dict):
            continue
        seat_qids = (entry.get("_claims") or {}).get("seat_qids") or []
        if not seat_qids:
            continue
        if any(lc not in entry for lc in lang_codes):
            candidate_admin_qids.append(qid)
            for sq in seat_qids:
                if sq not in concordances_db or not concordances_db.get(sq, {}).get("_sitelinks_checked"):
                    missing_seat_qids.add(sq)

    if missing_seat_qids and fetch_fn is not None:
        seat_list = sorted(missing_seat_qids)
        batches = [seat_list[i : i + 50] for i in range(0, len(seat_list), 50)]
        with ThreadPoolExecutor(max_workers=min(max_workers, 4)) as executor:
            futures = {executor.submit(fetch_fn, b, languages): b for b in batches}
            for future in as_completed(futures):
                for sq, langs in future.result().items():
                    concordances_db.setdefault(sq, {}).update(langs)

    inherited_count = 0
    for qid in candidate_admin_qids:
        entry = concordances_db.get(qid, {})
        claims = entry.get("_claims") or {}
        admin_stems = {
            normalize_core_place_name(s)
            for s in [
                (entry.get("en") or {}).get("value", ""),
                claims.get("en_raw", ""),
                *((qid_fallback_names or {}).get(qid) or []),
            ]
            if s
        } - {""}
        if not admin_stems:
            continue
        for sq in claims.get("seat_qids") or []:
            seat_entry = concordances_db.get(sq)
            if not isinstance(seat_entry, dict):
                continue
            seat_claims = seat_entry.get("_claims") or {}
            seat_stems = {
                normalize_core_place_name(s)
                for s in [
                    (seat_entry.get("en") or {}).get("value", ""),
                    seat_claims.get("en_raw", ""),
                ]
                if s
            } - {""}
            if not (admin_stems & seat_stems):
                continue
            for lc in lang_codes:
                if lc not in entry and isinstance(seat_entry.get(lc), dict) and seat_entry[lc].get("value"):
                    entry[lc] = {
                        "value": seat_entry[lc]["value"],
                        "source": seat_entry[lc].get("source", "wikidata"),
                    }
                    inherited_count += 1
    return inherited_count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db")
    parser.add_argument("--input", type=Path, default=ROOT / "data/stitched_global_l2.geojson")
    parser.add_argument("--output", type=Path, default=ROOT / "data/i18n_work/concordances_i18n.json")
    parser.add_argument(
        "--enrichment",
        type=Path,
        default=ROOT / "data/i18n_work/concordance_enrichment.json",
        help="Optional concordance_enrichment.json containing recovered wd/gn IDs",
    )
    parser.add_argument(
        "--alternate-names",
        type=Path,
        help="Path to offline GeoNames alternateNamesV2.txt (checked before Wikidata/GeoNames API)",
    )
    parser.add_argument(
        "--geonames-username",
        default=os.environ.get("GEONAMES_USERNAME"),
        help="GeoNames API username for fallback when alternateNamesV2.txt and Wikidata miss",
    )
    parser.add_argument("--countries", default="", help="Optional comma-separated ISO2 filter")
    parser.add_argument("--skip-wikidata", action="store_true")
    parser.add_argument("--refresh-sitelinks", action="store_true", help="Fetch sitelinks for QIDs not yet checked")
    args = parser.parse_args()

    cfg = load_config(args.config)
    languages = cfg["languages"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    country_filter = {c.strip().upper() for c in args.countries.split(",") if c.strip()} or None

    concordances_db: dict[str, dict[str, dict]] = {}
    if args.output.exists():
        try:
            concordances_db = json.loads(args.output.read_text(encoding="utf-8"))
        except Exception:
            concordances_db = {}

    print(f"Collecting Wikidata & GeoNames IDs (input={args.input}, db={args.db})...")
    target_qids, target_gn_ids = collect_concordances(
        args.input, args.enrichment, args.db, country_filter
    )
    print(f"Found {len(target_qids):,} Wikidata Q-IDs and {len(target_gn_ids):,} GeoNames IDs.")

    qid_fallback_names: dict[str, list[str]] = {}
    if getattr(args, "db", None) and args.db.is_file():
        import sqlite3

        _c = sqlite3.connect(str(args.db))
        try:
            for qid, en_def, loc_def in _c.execute(
                """
                SELECT ei.id_value, e.en_default, e.local_default
                FROM entity_identifiers ei
                JOIN entities e ON e.stable_id = ei.stable_id
                WHERE ei.id_type = 'wd'
                """
            ):
                qid_fallback_names.setdefault(qid, []).extend([en_def or "", loc_def or ""])
        finally:
            _c.close()

    # 1. Wikidata API (for missing Q-IDs, missing _claims/seat_qids, or sitelinks backfill)
    if not args.skip_wikidata and target_qids:
        pending_qids = [
            q for q in target_qids
            if q not in concordances_db
            or "_claims" not in concordances_db.get(q, {})
            or (args.refresh_sitelinks and not concordances_db.get(q, {}).get("_sitelinks_checked"))
            or (args.refresh_sitelinks and "zh" not in concordances_db.get(q, {}) and not concordances_db.get(q, {}).get("_seat_checked"))
        ]
        print(f"Fetching {len(pending_qids):,} pending Q-IDs (labels + P1566/P300/P298/P36) from Wikidata...", flush=True)
        batches = [pending_qids[i : i + 50] for i in range(0, len(pending_qids), 50)]
        completed = 0
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(fetch_wikidata_batch, b, languages): b for b in batches}
            for future in as_completed(futures):
                for qid, langs in future.result().items():
                    concordances_db.setdefault(qid, {}).update(langs)
                completed += 1
                if completed % 25 == 0 or completed == len(batches):
                    tmp = args.output.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps(concordances_db, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    os.replace(tmp, args.output)
                    print(f"  [Wikidata] Checkpoint {completed}/{len(batches)} batches ({len(concordances_db):,} entries)", flush=True)

        inherited = inherit_eponymous_seat_translations(
            concordances_db,
            target_qids,
            languages,
            qid_fallback_names=qid_fallback_names,
            fetch_fn=fetch_wikidata_batch,
        )
        if inherited:
            print(f"Inherited {inherited:,} multilingual labels from eponymous P36/P138 seats.")

    # Expand target_gn_ids with GeoNames IDs discovered via Wikidata P1566
    gn_set = set(target_gn_ids)
    for entry in concordances_db.values():
        if isinstance(entry, dict):
            gn_from_wd = (entry.get("_claims") or {}).get("gn")
            if gn_from_wd is not None and str(gn_from_wd).isdigit():
                gn_set.add(str(gn_from_wd))
    target_gn_ids = sorted(gn_set)
    print(f"Total GeoNames IDs after Wikidata P1566 expansion: {len(target_gn_ids):,}")

    # 2. Offline GeoNames alternateNamesV2.txt
    if args.alternate_names and target_gn_ids:
        print(f"Scanning offline GeoNames {args.alternate_names}...")
        offline = load_geonames_alternate_names(args.alternate_names, set(target_gn_ids), languages)
        for gn_id, langs in offline.items():
            concordances_db.setdefault(gn_id, {}).update(langs)
        print(f"Matched {len(offline):,} GeoNames IDs from alternateNamesV2.txt.")

    # 3. GeoNames REST API (fallback for missing gn:id entries)
    if args.geonames_username and target_gn_ids:
        pending_gn = [g for g in target_gn_ids if g not in concordances_db]
        print(f"Fetching {len(pending_gn):,} pending GeoNames IDs via GeoNames API...")
        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {
                executor.submit(fetch_geonames_api_one, g, args.geonames_username, languages): g
                for g in pending_gn
            }
            for future in as_completed(futures):
                gn_id = futures[future]
                langs = future.result()
                if langs:
                    concordances_db.setdefault(gn_id, {}).update(langs)

    tmp = args.output.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(concordances_db, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.output)
    print(f"Saved {len(concordances_db):,} authority entries to {args.output}")
    if getattr(args, "db", None) and args.db.is_file():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from db_manager import open_db, sync_config_to_db, upsert_identifier, upsert_translation, utc_now

        conn = open_db(args.db)
        try:
            _, lang_rules = sync_config_to_db(conn, args.config)
            now = utc_now()
            # Purge previously imported foreign-admin-prefixed English labels so clean WOF defaults remain intact
            bad_en_rows = [
                (r["stable_id"], r["source_code"], r["name_value"])
                for r in conn.execute(
                    """
                    SELECT stable_id, source_code, name_value
                    FROM translations
                    WHERE lang_code = 'en'
                      AND source_code IN ('wikidata', 'wikidata_sitelink', 'wikipedia', 'osm')
                    """
                )
                if has_untranslated_foreign_admin_prefix(r["name_value"])
            ]
            if bad_en_rows:
                conn.executemany(
                    "DELETE FROM translations WHERE lang_code = 'en' AND stable_id = ? AND source_code = ? AND name_value = ?",
                    bad_en_rows,
                )
            wd_to_sids: dict[str, list[str]] = {}
            gn_to_sids: dict[str, list[str]] = {}
            for r in conn.execute("SELECT stable_id, id_type, id_value FROM entity_identifiers WHERE id_type IN ('wd','gn')"):
                (wd_to_sids if r["id_type"] == "wd" else gn_to_sids).setdefault(r["id_value"], []).append(r["stable_id"])
            db_rows = 0
            for key, entry in concordances_db.items():
                if not isinstance(entry, dict):
                    continue
                if key.startswith("Q") and key in wd_to_sids:
                    claims = entry.get("_claims") or {}
                    for sid in wd_to_sids[key]:
                        if claims.get("gn"):
                            upsert_identifier(conn, sid, "gn", str(claims["gn"]), "wikidata_p1566")
                            gn_to_sids.setdefault(str(claims["gn"]), []).append(sid)
                        if claims.get("iso"):
                            upsert_identifier(conn, sid, "iso3166_1_a2" if len(str(claims["iso"])) == 2 else "iso3166_2", str(claims["iso"]).upper(), "wikidata_p300")
                        if claims.get("iso3"):
                            upsert_identifier(conn, sid, "iso3166_1_a3", str(claims["iso3"]).upper(), "wikidata_p298")
                    sids = wd_to_sids[key]
                elif key.isdigit() and key in gn_to_sids:
                    sids = gn_to_sids[key]
                else:
                    continue
                for sid in sids:
                    for lc, vo in entry.items():
                        if lc.startswith("_") or lc not in lang_rules or not isinstance(vo, dict):
                            continue
                        val = vo.get("value")
                        if not val:
                            continue
                        if lc == "en" and has_untranslated_foreign_admin_prefix(val):
                            continue
                        if lc == "zh":
                            val = _normalize_zh_simplified(val)
                        src = vo.get("source", "wikidata")
                        upsert_translation(conn, sid, lc, src, val, lang_rules, now)
                        db_rows += 1
            conn.commit()
            print(f"[DB] Upserted {db_rows:,} Wikidata/GeoNames translations into {args.db}")
        finally:
            conn.close()


if __name__ == "__main__":
    main()
