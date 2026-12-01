#!/usr/bin/env python3
"""
Traverse countries in `terrabound_i18n.db` on Wikipedia (`en.wikipedia.org`),
discover administrative subdivisions and subordinate municipalities/towns,
extract coordinates, postal codes, dialing/area codes, and multilingual names,
associate each place with existing entity codes via Wikidata QID or spatial
point-in-polygon (`shapely.STRtree`), save places separately into
`wikipedia_places` / `wikipedia_place_names`, and import matching multilingual
names into `translations` with `source_code = 'wikipedia'` (priority 25,
immediately below `wikidata`).
"""

from __future__ import annotations

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any

import requests
from shapely.geometry import Point, shape
from shapely.strtree import STRtree

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "i18n"))

from db_manager import is_script_valid, open_db, sanitize_translation_value, sync_config_to_db, utc_now
from geojson_stream import features as geojson_features
from transliterator import (
    has_untranslated_foreign_admin_prefix,
    normalize_core_place_name,
    normalize_zh_simplified as _normalize_zh_simplified,
)

DEFAULT_DB = ROOT / "data" / "i18n_work" / "terrabound_i18n.db"
DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_GEOJSON = ROOT / "temp" / "stitched_global_latest.geojson"
DEFAULT_CACHE = ROOT / "data" / "i18n_work" / "wikipedia_places_cache.json"

WIKI_API = "https://en.wikipedia.org/w/api.php"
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

TARGET_WIKI_LANGS = ("zh", "ja", "ko", "fr", "es", "de", "ru", "ar")
LEVEL_RANK = {"adm4": 0, "adm3": 1, "adm2": 2, "adm1": 3, "adm0": 4}

COUNTRY_NAME_ALIASES: dict[str, list[str]] = {
    "US": ["the United States", "United States"],
    "GB": ["the United Kingdom", "United Kingdom"],
    "PH": ["the Philippines", "Philippines"],
    "NL": ["the Netherlands", "Netherlands"],
    "BS": ["the Bahamas", "Bahamas"],
    "GM": ["the Gambia", "Gambia"],
    "CZ": ["the Czech Republic", "Czechia"],
    "CI": ["Ivory Coast", "Côte d'Ivoire"],
    "KR": ["South Korea"],
    "KP": ["North Korea"],
    "CD": ["the Democratic Republic of the Congo", "DR Congo"],
    "CG": ["the Republic of the Congo"],
    "AE": ["the United Arab Emirates"],
    "DO": ["the Dominican Republic"],
    "CF": ["the Central African Republic"],
    "MK": ["North Macedonia"],
    "SZ": ["Eswatini"],
    "TL": ["East Timor", "Timor-Leste"],
    "TW": ["Taiwan"],
    "PS": ["Palestine", "the State of Palestine"],
    "HK": ["Hong Kong"],
    "MO": ["Macau", "Macao"],
    "VA": ["Vatican City"],
    "TR": ["Turkey", "Türkiye"],
    "CV": ["Cape Verde", "Cabo Verde"],
    "FO": ["the Faroe Islands", "Faroe Islands"],
    "MV": ["the Maldives", "Maldives"],
    "MH": ["the Marshall Islands", "Marshall Islands"],
    "SB": ["the Solomon Islands", "Solomon Islands"],
    "KY": ["the Cayman Islands", "Cayman Islands"],
    "TC": ["the Turks and Caicos Islands", "Turks and Caicos Islands"],
    "FK": ["the Falkland Islands", "Falkland Islands"],
    "FM": ["the Federated States of Micronesia", "Micronesia"],
    "VI": ["the United States Virgin Islands", "U.S. Virgin Islands"],
    "VG": ["the British Virgin Islands", "British Virgin Islands"],
    "MP": ["the Northern Mariana Islands", "Northern Mariana Islands"],
    "CK": ["the Cook Islands", "Cook Islands"],
}

CLDR_TERRITORIES_URL = (
    "https://raw.githubusercontent.com/unicode-org/cldr-json/main/"
    "cldr-json/cldr-localenames-full/main/en/territories.json"
)
SKIP_CLDR_CODES = {"EU", "EZ", "UN", "ZZ", "QO", "XA", "XB"}


def load_cldr_countries() -> dict[str, str]:
    """Fetch full ISO 3166-1 / CLDR 2-letter country/region list."""
    try:
        r = requests.get(CLDR_TERRITORIES_URL, headers=HEADERS, proxies=PROXIES, timeout=20)
        if r.status_code == 200:
            t = r.json().get("main", {}).get("en", {}).get("localeDisplayNames", {}).get("territories", {})
            return {
                k: v
                for k, v in t.items()
                if len(k) == 2 and k.isalpha() and k.isupper() and k not in SKIP_CLDR_CODES and v
            }
    except Exception as exc:
        print(f"Warning: failed to fetch CLDR territories ({exc}); falling back to DB entities only.")
    return {}

SKIP_CAT_KEYWORDS = (
    "history", "people", "buildings", "structures", "transport", "economy",
    "politics", "elections", "lists of", "templates", "stubs", "images",
    "maps", "former ", "disestablished", "proposed ", "geography of",
    "climate", "demographics", "education", "sports", "culture", "religion",
    "military", "crime", "law", "media", "parks", "rivers", "mountains",
    "railway", "airports", "bridges", "schools", "universities", "hospitals",
    "museums", "churches", "cemeteries", "twin towns", "sister cities",
    "redirects", "wikidata", "logos", "flags", "coats of arms", "electoral",
    "constituencies", "parliamentary", "census-designated", "ghost towns",
    "unincorporated", "neighborhoods", "neighbourhoods", "suburbs of",
)

SKIP_PAGE_PREFIXES = (
    "List of ", "Lists of ", "Outline of ", "Index of ", "Portal:",
    "Template:", "Category:", "Wikipedia:", "Help:", "File:", "Draft:",
)

_RE_DISAMBIG = re.compile(r"\s*\([^)]*\)$")
_RE_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_RE_REF = re.compile(r"<ref[^>]*>.*?</ref>|<ref[^/>]*/?>", re.DOTALL | re.IGNORECASE)
_RE_WIKILINK = re.compile(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]")
_RE_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
_RE_HTML_TAG = re.compile(r"<[^>]+>")


def _clean_infobox_val(raw: str) -> str:
    s = _RE_COMMENT.sub("", raw)
    s = _RE_REF.sub("", s)
    s = _RE_WIKILINK.sub(r"\1", s)
    for _ in range(3):
        s = _RE_TEMPLATE.sub("", s)
    s = _RE_HTML_TAG.sub(" ", s)
    s = s.replace("&nbsp;", " ").replace("&ndash;", "–").replace("&mdash;", "—")
    s = re.sub(r"\s+", " ", s).strip(" ,;|•·")
    if len(s) > 120:
        s = s[:120].strip()
    return s


def _extract_infobox_fields(wikitext: str) -> tuple[str, str, str]:
    """Return (postal_code, area_code, place_type) from section-0 wikitext."""
    postal = ""
    area = ""
    place_type = ""
    m_tmpl = re.search(r"\{\{\s*Infobox\s+([^\n|{}]+)", wikitext, re.IGNORECASE)
    if m_tmpl:
        place_type = m_tmpl.group(1).strip().lower()[:40]

    for line in wikitext.splitlines():
        if "|" not in line or "=" not in line:
            continue
        m = re.match(r"^\s*\|\s*([A-Za-z0-9_ -]+?)\s*=\s*(.+)$", line)
        if not m:
            continue
        key = m.group(1).strip().lower().replace(" ", "_")
        val = _clean_infobox_val(m.group(2))
        if not val:
            continue
        if not postal and key in (
            "postal_code", "postcode", "zip_code", "code_postal", "plz",
            "postal", "cep", "pin_code", "eircode",
        ):
            postal = val
        elif not area and key in (
            "area_code", "area_codes", "dialing_code", "calling_code",
            "telephone_code", "std_code", "dialling_code",
        ):
            area = val
        elif key == "settlement_type" and not place_type:
            place_type = val.lower()[:40]
    return postal, area, place_type


def _wiki_get(params: dict[str, Any]) -> dict[str, Any]:
    for attempt in range(1, 4):
        try:
            r = requests.get(
                WIKI_API, params=params, headers=HEADERS, proxies=PROXIES, timeout=25
            )
            if r.status_code == 200:
                return r.json()
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(1.5 * attempt)
                continue
            return {}
        except Exception:
            time.sleep(1.5 * attempt)
    return {}


def _category_members(cat_title: str, limit: int = 500) -> list[dict[str, Any]]:
    data = _wiki_get({
        "action": "query",
        "list": "categorymembers",
        "cmtitle": cat_title,
        "cmlimit": min(limit, 500),
        "cmtype": "page|subcat",
        "format": "json",
    })
    return data.get("query", {}).get("categorymembers", [])


def discover_country_pages(
    country_code: str,
    country_name: str,
    max_depth: int,
    max_pages: int,
) -> list[tuple[str, str]]:
    """BFS Wikipedia subdivision/municipality categories for a country.
    Returns list of (page_title, source_category).
    """
    names = list(COUNTRY_NAME_ALIASES.get(country_code, [country_name]))
    for extra in (
        country_name.replace(" & ", " and "),
        country_name.replace("St. ", "Saint "),
        country_name.replace(" & ", " and ").replace("St. ", "Saint "),
    ):
        if extra not in names:
            names.append(extra)
    seeds: list[str] = []
    for n in names:
        seeds.extend([
            f"Category:Subdivisions of {n}",
            f"Category:Administrative divisions of {n}",
            f"Category:Municipalities in {n}",
            f"Category:Municipalities of {n}",
            f"Category:Cities, towns and villages in {n}",
            f"Category:Cities and towns in {n}",
            f"Category:Cities in {n}",
            f"Category:Towns in {n}",
            f"Category:Populated places in {n}",
        ])

    visited_cats: set[str] = set()
    queue: deque[tuple[str, int]] = deque((s, 0) for s in seeds)
    pages: list[tuple[str, str]] = []
    seen_titles: set[str] = set()

    while queue and len(pages) < max_pages:
        cat, depth = queue.popleft()
        if cat in visited_cats:
            continue
        visited_cats.add(cat)
        members = _category_members(cat, limit=500)
        if not members:
            continue
        for m in members:
            ns = m.get("ns")
            title = m.get("title", "")
            if not title:
                continue
            if ns == 0:
                if title.startswith(SKIP_PAGE_PREFIXES):
                    continue
                if title not in seen_titles:
                    seen_titles.add(title)
                    pages.append((title, cat))
                    if len(pages) >= max_pages:
                        break
            elif ns == 14 and depth < max_depth:
                low = title.lower()
                if any(k in low for k in SKIP_CAT_KEYWORDS):
                    continue
                if title not in visited_cats:
                    queue.append((title, depth + 1))
    return pages


def fetch_page_batch(titles: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch coordinates, wikibase_item, langlinks, and section-0 infobox for <=50 titles.

    Follows MediaWiki `continue` tokens (`cocontinue`, `llcontinue`, `rvcontinue`, etc.)
    with `colimit=max` and `lllimit=max` so batches never lose coordinates or `zh` langlinks.
    """
    base_params: dict[str, Any] = {
        "action": "query",
        "titles": "|".join(titles),
        "prop": "coordinates|pageprops|langlinks|revisions",
        "colimit": "max",
        "ppprop": "wikibase_item",
        "lllimit": "max",
        "rvprop": "content",
        "rvslots": "main",
        "rvsection": 0,
        "redirects": 1,
        "format": "json",
    }
    merged_by_pid: dict[int, dict[str, Any]] = {}
    cont: dict[str, Any] = {}
    for _ in range(25):
        data = _wiki_get({**base_params, **cont})
        pages = data.get("query", {}).get("pages", {})
        for _pid_str, p in pages.items():
            pid = p.get("pageid")
            title = p.get("title")
            if not pid or not title:
                continue
            acc = merged_by_pid.setdefault(
                int(pid),
                {
                    "page_id": int(pid),
                    "en_title": title,
                    "wd_qid": None,
                    "lat": None,
                    "lon": None,
                    "wikitext": "",
                    "langlinks": {},
                },
            )
            coords = p.get("coordinates") or []
            if coords and acc["lat"] is None:
                acc["lat"] = coords[0].get("lat")
                acc["lon"] = coords[0].get("lon")
            qid = (p.get("pageprops") or {}).get("wikibase_item")
            if qid and not acc["wd_qid"]:
                acc["wd_qid"] = qid
            for ll in p.get("langlinks") or []:
                lang = ll.get("lang")
                val = ll.get("*")
                if lang in TARGET_WIKI_LANGS and val:
                    if lang == "zh":
                        val = _normalize_zh_simplified(val)
                    acc["langlinks"][lang] = val
            revs = p.get("revisions") or []
            if revs and not acc["wikitext"]:
                acc["wikitext"] = ((revs[0].get("slots") or {}).get("main") or {}).get("*") or ""
        next_cont = data.get("continue")
        if not next_cont:
            break
        cont = next_cont

    out: dict[str, dict[str, Any]] = {}
    for acc in merged_by_pid.values():
        postal, area, ptype = _extract_infobox_fields(acc["wikitext"])
        title = acc["en_title"]
        out[title] = {
            "page_id": acc["page_id"],
            "en_title": title,
            "wd_qid": acc["wd_qid"],
            "lat": acc["lat"],
            "lon": acc["lon"],
            "postal_code": postal,
            "area_code": area,
            "place_type": ptype or "place",
            "langlinks": acc["langlinks"],
        }
    return out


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


def _fetch_wikidata_backfill_batch(batch_qids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch P625 coordinates plus sitelinks/labels from Wikidata for <=50 QIDs."""
    wd_langs = ["zh-cn", "zh-hans", "zh", "ja", "ko", "fr", "es", "de", "ru", "ar"]
    wiki_sites = [f"{lc}wiki" for lc in TARGET_WIKI_LANGS]
    params = {
        "action": "wbgetentities",
        "ids": "|".join(batch_qids),
        "props": "labels|sitelinks|claims",
        "languages": "|".join(wd_langs),
        "sitefilter": "|".join(wiki_sites),
        "format": "json",
    }
    sess = _wd_session()
    for attempt in range(1, 4):
        try:
            r = sess.get(WIKIDATA_API, params=params, timeout=20)
            if r.status_code == 200:
                entities = r.json().get("entities", {})
                out: dict[str, dict[str, Any]] = {}
                for qid, ent in entities.items():
                    claims = ent.get("claims") or {}
                    lat, lon = None, None
                    for stmt in claims.get("P625") or []:
                        if stmt.get("rank") == "deprecated":
                            continue
                        val = (stmt.get("mainsnak") or {}).get("datavalue", {}).get("value")
                        if isinstance(val, dict) and val.get("latitude") is not None and val.get("longitude") is not None:
                            lat = float(val["latitude"])
                            lon = float(val["longitude"])
                            break
                    sitelinks = ent.get("sitelinks") or {}
                    labels = ent.get("labels") or {}
                    lls: dict[str, str] = {}
                    for lc in TARGET_WIKI_LANGS:
                        site_title = (sitelinks.get(f"{lc}wiki") or {}).get("title", "")
                        if site_title and ":" not in site_title:
                            val_str = _RE_DISAMBIG.sub("", site_title).strip()
                        else:
                            val_str = ""
                            tag_order = ("zh-cn", "zh-hans", "zh") if lc == "zh" else (lc,)
                            for tag in tag_order:
                                cand = (labels.get(tag) or {}).get("value", "")
                                if cand:
                                    val_str = cand.strip()
                                    break
                        if val_str:
                            if lc == "zh":
                                val_str = _normalize_zh_simplified(val_str)
                            lls[lc] = val_str
                    out[qid] = {"lat": lat, "lon": lon, "langlinks": lls}
                return out
            time.sleep(1.5 * attempt)
        except Exception:
            time.sleep(1.5 * attempt)
    return {}


def backfill_cache_from_wikidata(
    cache: dict[str, dict[str, Any]],
    country_filter: set[str] | None = None,
    workers: int = 4,
    batch_fn=_fetch_wikidata_backfill_batch,
    candidate_qids: set[str] | None = None,
    candidate_cores: set[str] | None = None,
    local_concordances: dict[str, Any] | None = None,
    local_coords: dict[str, tuple[float, float]] | None = None,
) -> tuple[int, int]:
    """Backfill missing P625 coordinates and truncated langlinks for cached Wikipedia places."""
    coords_filled = 0
    langs_filled = 0
    qid_to_recs: dict[str, list[dict[str, Any]]] = {}

    for rec in cache.values():
        qid = rec.get("wd_qid")
        if not isinstance(qid, str) or not qid.startswith("Q"):
            continue
        cc = str(rec.get("country_code_hint") or "").strip().upper()
        if country_filter and cc not in country_filter:
            continue

        # 1. Hydrate immediately from local caches (`concordances_i18n.json` + `dr5hn_places`) without network calls
        if local_coords and qid in local_coords and (rec.get("lat") is None or rec.get("lon") is None):
            rec["lat"], rec["lon"] = local_coords[qid]
            coords_filled += 1
        if local_concordances and isinstance(local_concordances.get(qid), dict):
            c_ent = local_concordances[qid]
            lls = rec.setdefault("langlinks", {})
            for lc in TARGET_WIKI_LANGS:
                vo = c_ent.get(lc)
                val = vo.get("value") if isinstance(vo, dict) else None
                if val and lc not in lls:
                    lls[lc] = _normalize_zh_simplified(val) if lc == "zh" else val
                    langs_filled += 1

        # 2. Queue network fetch ONLY for entity-matching candidates (when filter sets are supplied)
        if candidate_qids is not None and candidate_cores is not None:
            t_core = _norm_name(rec.get("en_title") or "")
            if qid not in candidate_qids and t_core not in candidate_cores:
                continue

        lls = rec.get("langlinks") or {}
        if rec.get("lat") is None or rec.get("lon") is None or "zh" not in lls:
            qid_to_recs.setdefault(qid, []).append(rec)

    qids = sorted(qid_to_recs)
    if not qids:
        return coords_filled, langs_filled
    batches = [qids[i : i + 50] for i in range(0, len(qids), 50)]
    eff_workers = max(1, min(workers, 4))
    print(f"  Querying Wikidata API for {len(qids)} entity-candidate QIDs ({len(batches)} batches, workers={eff_workers})...", flush=True)
    done_b = 0
    with ThreadPoolExecutor(max_workers=eff_workers) as pool:
        futs = {pool.submit(batch_fn, b): b for b in batches}
        for fut in as_completed(futs):
            for qid, info in fut.result().items():
                for rec in qid_to_recs.get(qid, []):
                    if (rec.get("lat") is None or rec.get("lon") is None) and info.get("lat") is not None:
                        rec["lat"] = info["lat"]
                        rec["lon"] = info["lon"]
                        coords_filled += 1
                    lls = rec.setdefault("langlinks", {})
                    for lc, val in (info.get("langlinks") or {}).items():
                        if val and (lc not in lls or lc == "zh"):
                            if lc not in lls:
                                langs_filled += 1
                            lls[lc] = val
            done_b += 1
            if done_b % 25 == 0 or done_b == len(batches):
                print(f"  [Wikidata Backfill] {done_b}/{len(batches)} batches (+{coords_filled} coords, +{langs_filled} langlinks)", flush=True)
    return coords_filled, langs_filled


def build_spatial_index(geojson_path: Path):
    """Load Schema 1 GeoJSON into a shapely STRtree for fast PIP lookup."""
    resolved_path = geojson_path
    if not resolved_path.is_file():
        alt_path = ROOT / "data" / "stitched_global_l2.geojson"
        if alt_path.is_file():
            resolved_path = alt_path
        else:
            print(f"Note: {geojson_path} not found; skipping spatial STRtree (using QID + country-name matching).")
            return None, [], []
    geoms = []
    meta: list[tuple[str, str, str, str]] = []  # (stable_id, country_code, level, en_default)
    for feat in geojson_features(resolved_path):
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
            if isinstance(name_obj, dict):
                en_nm = str(name_obj.get("en") or name_obj.get("local") or "")
            else:
                en_nm = str(name_obj or "")
            try:
                g = shape(geom_dict)
            except Exception:
                break
            geoms.append(g)
            meta.append((sid, cc, level, en_nm))
            break
    tree = STRtree(geoms) if geoms else None
    return tree, geoms, meta


def _norm_name(s: str) -> str:
    s = _RE_DISAMBIG.sub("", s).strip()
    if "," in s:
        s = s.split(",", 1)[0].strip()
    return normalize_core_place_name(s) or re.sub(r"\s+", " ", s).lower()


def _seed_cache_from_db(conn: sqlite3.Connection, cache: dict[str, dict[str, Any]], country_filter: set[str] | None) -> int:
    """Populate missing cache entries from existing `wikipedia_places` rows in SQLite."""
    sql = "SELECT page_id, en_title, wd_qid, country_code, place_type, lat, lon, postal_code, area_code, source_category FROM wikipedia_places"
    params: list[Any] = []
    if country_filter:
        placeholders = ",".join("?" for _ in country_filter)
        sql += f" WHERE country_code IN ({placeholders})"
        params.extend(sorted(country_filter))
    rows = conn.execute(sql, params).fetchall()
    if not rows:
        return 0
    pids = [int(r["page_id"]) for r in rows]
    names_by_pid: dict[int, dict[str, str]] = {}
    for i in range(0, len(pids), 500):
        chunk = pids[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        for nr in conn.execute(
            f"SELECT page_id, lang_code, name FROM wikipedia_place_names WHERE page_id IN ({ph})",
            chunk,
        ):
            if nr["lang_code"] in TARGET_WIKI_LANGS:
                names_by_pid.setdefault(int(nr["page_id"]), {})[nr["lang_code"]] = nr["name"]
    added = 0
    for r in rows:
        title = r["en_title"]
        if not title or title in cache:
            continue
        pid = int(r["page_id"])
        cache[title] = {
            "page_id": pid,
            "en_title": title,
            "wd_qid": r["wd_qid"],
            "lat": r["lat"],
            "lon": r["lon"],
            "postal_code": r["postal_code"] or "",
            "area_code": r["area_code"] or "",
            "place_type": r["place_type"] or "place",
            "country_code_hint": r["country_code"] or "",
            "source_category": r["source_category"] or "",
            "langlinks": names_by_pid.get(pid, {}),
        }
        added += 1
    return added


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Traverse Wikipedia by country for subdivisions/towns, coordinates, postal/area codes, and multilingual names."
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--geojson", type=Path, default=DEFAULT_GEOJSON)
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--countries", default="", help="Comma-separated ISO2 codes (default: all)")
    parser.add_argument("--max-depth", type=int, default=2)
    parser.add_argument("--max-pages-per-country", type=int, default=300)
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--from-cache", action="store_true", help="Skip Wikipedia API discovery/fetch and ingest from cache/DB")
    parser.add_argument(
        "--backfill-from-wikidata",
        action="store_true",
        help="Batch-backfill missing P625 coordinates and truncated langlinks from Wikidata QIDs",
    )
    parser.add_argument(
        "--geonames-all",
        type=Path,
        default=ROOT / "data" / "geonames" / "allCountries.txt",
        help="Optional permissive GeoNames allCountries.txt (`CC-BY 4.0`) for offline QID coordinate hydration",
    )
    dr_grp = parser.add_mutually_exclusive_group()
    dr_grp.add_argument("--enable-dr5hn", dest="enable_dr5hn", action="store_const", const=True, help="Allow hydrating local coordinates from `dr5hn_places` (ODbL-1.0)")
    dr_grp.add_argument("--disable-dr5hn", dest="enable_dr5hn", action="store_const", const=False, help="Skip `dr5hn_places` coordinate hydration (use GeoNames CC-BY + Wikidata P625 CC0)")
    parser.add_argument("--only-missing-territories", action="store_true", help="Only scrape CLDR territories not already in entities(level='country')")
    args = parser.parse_args()

    conn = open_db(args.db)
    _cfg, lang_rules = sync_config_to_db(conn, args.config)
    use_dr5hn = (
        bool((_cfg.get("source_switches") or {}).get("dr5hn", False))
        if args.enable_dr5hn is None
        else bool(args.enable_dr5hn)
    )
    country_filter = {c.strip().upper() for c in args.countries.split(",") if c.strip()} or None

    db_countries = {
        r["country_code"]: {"stable_id": r["stable_id"], "country_code": r["country_code"], "en_default": r["en_default"]}
        for r in conn.execute("SELECT stable_id, country_code, en_default FROM entities WHERE level = 'adm0'")
    }
    cldr_countries = {} if args.from_cache else load_cldr_countries()
    merged_countries: dict[str, dict[str, Any]] = {}
    for cc, en_name in cldr_countries.items():
        merged_countries[cc] = {"stable_id": None, "country_code": cc, "en_default": en_name}
    for cc, row in db_countries.items():
        merged_countries[cc] = row

    if country_filter:
        countries = [merged_countries[c] for c in sorted(country_filter) if c in merged_countries]
    elif args.only_missing_territories:
        countries = [merged_countries[c] for c in sorted(merged_countries) if c not in db_countries]
    else:
        countries = [merged_countries[c] for c in sorted(merged_countries)]
    print(
        f"Target countries: {len(countries)} (db={len(db_countries)}, cldr={len(cldr_countries)}, "
        f"max_depth={args.max_depth}, max_pages={args.max_pages_per_country})"
    )

    cache: dict[str, dict[str, Any]] = {}
    if args.cache.is_file():
        try:
            cache = json.loads(args.cache.read_text(encoding="utf-8"))
            print(f"Loaded {len(cache)} cached Wikipedia pages from {args.cache}")
        except Exception:
            cache = {}
    seeded = _seed_cache_from_db(conn, cache, country_filter)
    if seeded:
        print(f"Seeded {seeded} existing Wikipedia place records from SQLite DB.")

    # 1. Discover pages per country
    if not args.from_cache:
        country_pages: dict[str, list[tuple[str, str]]] = {}
        all_titles_to_fetch: list[tuple[str, str, str]] = []  # (title, cc, src_cat)
        seen_fetch: set[str] = set()

        def _discover_one(row):
            cc = row["country_code"]
            en_name = row["en_default"]
            return cc, discover_country_pages(cc, en_name, args.max_depth, args.max_pages_per_country)

        t0 = time.time()
        with ThreadPoolExecutor(max_workers=min(args.workers, 6)) as pool:
            futs = [pool.submit(_discover_one, r) for r in countries]
            done = 0
            for fut in as_completed(futs):
                cc, plist = fut.result()
                country_pages[cc] = plist
                for title, cat in plist:
                    if title not in cache and title not in seen_fetch:
                        seen_fetch.add(title)
                        all_titles_to_fetch.append((title, cc, cat))
                done += 1
                if done % 20 == 0 or done == len(countries):
                    print(f"  Discovery [{done}/{len(countries)} countries] queued_new_pages={len(all_titles_to_fetch)} ({time.time()-t0:.1f}s)")

        # 2. Fetch details in batches of 50
        if all_titles_to_fetch:
            title_meta = {t: (cc, cat) for t, cc, cat in all_titles_to_fetch}
            titles_list = [t for t, _, _ in all_titles_to_fetch]
            batches = [titles_list[i : i + 50] for i in range(0, len(titles_list), 50)]
            print(f"Fetching {len(titles_list)} Wikipedia pages in {len(batches)} batches...")
            done_b = 0
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futs = {pool.submit(fetch_page_batch, b): b for b in batches}
                for fut in as_completed(futs):
                    res = fut.result()
                    for title, rec in res.items():
                        cc, cat = title_meta.get(title, ("", ""))
                        if cc:
                            rec["country_code_hint"] = cc
                            rec["source_category"] = cat
                        cache[title] = rec
                    done_b += 1
                    if done_b % 30 == 0 or done_b == len(batches):
                        args.cache.parent.mkdir(parents=True, exist_ok=True)
                        args.cache.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
                        print(f"  Fetched [{done_b}/{len(batches)} batches] cached={len(cache)} ({time.time()-t0:.1f}s)")
        else:
            # Ensure cache records from country_pages have hints
            for cc, plist in country_pages.items():
                for title, cat in plist:
                    if title in cache and not cache[title].get("country_code_hint"):
                        cache[title]["country_code_hint"] = cc
                        cache[title]["source_category"] = cat

    if args.backfill_from_wikidata:
        print("Backfilling missing P625 coordinates and langlinks from local caches + Wikidata...", flush=True)
        cand_qids = {
            r[0] for r in conn.execute("SELECT id_value FROM entity_identifiers WHERE id_type = 'wd'")
        }
        cand_cores: set[str] = set()
        for r in conn.execute("SELECT en_default, local_default FROM entities"):
            for raw_nm in (r[0], r[1]):
                if raw_nm:
                    nc = _norm_name(raw_nm)
                    if nc:
                        cand_cores.add(nc)
        local_conc_path = ROOT / "data" / "i18n_work" / "concordances_i18n.json"
        local_conc = json.loads(local_conc_path.read_text(encoding="utf-8")) if local_conc_path.is_file() else {}
        local_coords: dict[str, tuple[float, float]] = {}
        # 1a. Permissive offline GeoNames allCountries.txt (`CC-BY 4.0`) via entity_identifiers (`gn` <-> `wd`)
        if args.geonames_all and args.geonames_all.is_file():
            gn_to_qids: dict[str, list[str]] = {}
            for gn_id, qid in conn.execute(
                """
                SELECT g.id_value, w.id_value
                FROM entity_identifiers g
                JOIN entity_identifiers w ON w.stable_id = g.stable_id
                WHERE g.id_type = 'gn' AND w.id_type = 'wd'
                """
            ):
                gn_to_qids.setdefault(str(gn_id), []).append(str(qid))
            if gn_to_qids:
                with args.geonames_all.open("r", encoding="utf-8", errors="replace") as gf:
                    for line in gf:
                        parts = line.split("\t", 6)
                        if len(parts) >= 6 and parts[0] in gn_to_qids:
                            try:
                                glat, glon = float(parts[4]), float(parts[5])
                                for qid in gn_to_qids[parts[0]]:
                                    local_coords.setdefault(qid, (glat, glon))
                            except ValueError:
                                pass
        # 1b. Optional ODbL `dr5hn_places` cache (only when dr5hn switch is explicitly enabled)
        if use_dr5hn:
            try:
                for r in conn.execute("SELECT wd_qid, lat, lon FROM dr5hn_places WHERE wd_qid IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL"):
                    local_coords.setdefault(r[0], (float(r[1]), float(r[2])))
            except sqlite3.OperationalError:
                pass
        c_filled, l_filled = backfill_cache_from_wikidata(
            cache,
            country_filter=country_filter,
            workers=args.workers,
            candidate_qids=cand_qids,
            candidate_cores=cand_cores,
            local_concordances=local_conc,
            local_coords=local_coords,
        )
        print(f"Wikidata backfill complete: +{c_filled} coordinates, +{l_filled} langlinks.", flush=True)
        if (c_filled or l_filled) and args.cache.parent.exists():
            args.cache.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")

    # 3. Build spatial index, QID map & unambiguous (country, core_name) fallback map
    print(f"Building spatial index from {args.geojson}...")
    tree, geoms, meta = build_spatial_index(args.geojson)
    print(f"Spatial index ready ({len(geoms)} polygons).")

    qid_to_sid: dict[str, tuple[str, str]] = {}
    for r in conn.execute(
        "SELECT ei.id_value, e.stable_id, e.country_code FROM entity_identifiers ei JOIN entities e ON e.stable_id = ei.stable_id WHERE ei.id_type = 'wd'"
    ):
        qid_to_sid[r[0]] = (r[1], r[2])

    sid_to_cores: dict[str, set[str]] = {}
    cc_core_candidates: dict[tuple[str, str], set[str]] = {}
    for r in conn.execute("SELECT stable_id, country_code, level, en_default, local_default FROM entities"):
        sid = r["stable_id"]
        cc = (r["country_code"] or "").strip().upper()
        lvl = r["level"]
        cores = {
            _norm_name(r["en_default"] or ""),
            _norm_name(r["local_default"] or ""),
        } - {""}
        sid_to_cores[sid] = cores
        if cc and lvl != "adm0":
            for c_nm in cores:
                cc_core_candidates.setdefault((cc, c_nm), set()).add(sid)

    country_unique_core_to_sid: dict[tuple[str, str], str] = {
        key: next(iter(sids))
        for key, sids in cc_core_candidates.items()
        if len(sids) == 1
    }

    # 4. Link & upsert into SQLite
    now = utc_now()
    wp_rows: list[tuple[Any, ...]] = []
    wp_name_rows: list[tuple[Any, ...]] = []
    trans_rows: list[tuple[Any, ...]] = []
    stats = {"qid": 0, "spatial_pip": 0, "country_name": 0, "country_only": 0}

    seen_pids: set[int] = set()
    for rec in cache.values():
        pid = rec.get("page_id")
        en_title = rec.get("en_title")
        if not pid or not en_title or pid in seen_pids:
            continue
        cc_hint = str(rec.get("country_code_hint") or "").strip().upper()
        if country_filter and cc_hint and cc_hint not in country_filter:
            continue
        seen_pids.add(pid)
        qid = rec.get("wd_qid")
        lat = rec.get("lat")
        lon = rec.get("lon")
        title_core = _norm_name(en_title)

        matched_sid = None
        matched_cc = cc_hint
        match_method = "country_only"

        if qid and qid in qid_to_sid:
            matched_sid, matched_cc = qid_to_sid[qid]
            match_method = "qid"
            stats["qid"] += 1
        elif tree is not None and lat is not None and lon is not None:
            pt = Point(float(lon), float(lat))
            cand_idxs = tree.query(pt)
            best = None
            best_named = None
            for idx in cand_idxs:
                if geoms[idx].covers(pt):
                    sid, cc, lvl, _ = meta[idx]
                    rank = LEVEL_RANK.get(lvl, 9)
                    if best is None or rank < best[0]:
                        best = (rank, sid, cc)
                    if title_core and title_core in sid_to_cores.get(sid, set()):
                        if best_named is None or rank < best_named[0]:
                            best_named = (rank, sid, cc)
            chosen = best_named or best
            if chosen is not None:
                _, matched_sid, matched_cc = chosen
                match_method = "spatial_pip"
                stats["spatial_pip"] += 1

        if (
            matched_sid is None
            or (match_method == "spatial_pip" and title_core not in sid_to_cores.get(matched_sid, set()))
        ) and matched_cc and title_core:
            uniq_sid = country_unique_core_to_sid.get((matched_cc, title_core))
            if uniq_sid:
                if match_method == "spatial_pip":
                    stats["spatial_pip"] -= 1
                matched_sid = uniq_sid
                match_method = "country_name"
                stats["country_name"] += 1

        if matched_sid is None:
            stats["country_only"] += 1

        wp_rows.append((
            pid,
            en_title,
            qid,
            matched_cc,
            matched_sid,
            match_method,
            rec.get("place_type") or "place",
            lat,
            lon,
            rec.get("postal_code") or None,
            rec.get("area_code") or None,
            rec.get("source_category") or None,
            now,
        ))

        # Collect multilingual names
        clean_en = _RE_DISAMBIG.sub("", en_title).strip()
        lang_entries: dict[str, tuple[str, str]] = {}
        if clean_en and not has_untranslated_foreign_admin_prefix(clean_en):
            lang_entries["en"] = (clean_en, "en")
        lls = rec.get("langlinks") or {}
        for wl in TARGET_WIKI_LANGS:
            val = lls.get(wl)
            if not val:
                continue
            clean_val = _RE_DISAMBIG.sub("", val).strip()
            if wl == "zh":
                clean_val = _normalize_zh_simplified(clean_val)
            if clean_val:
                lang_entries[wl] = (clean_val, wl)

        for lc, (nm, wl) in lang_entries.items():
            wp_name_rows.append((pid, lc, nm, wl))

        # Push into `translations` when QID, unambiguous country+name, or PIP+core-name matches
        is_exact_entity = False
        if matched_sid:
            if match_method in ("qid", "country_name"):
                is_exact_entity = True
            elif match_method == "spatial_pip":
                if title_core and title_core in sid_to_cores.get(matched_sid, set()):
                    is_exact_entity = True

        if is_exact_entity and matched_sid:
            for lc, (nm, _wl) in lang_entries.items():
                rule = lang_rules.get(lc)
                if not rule:
                    continue
                clean_nm = sanitize_translation_value(nm, lc, "wikipedia")
                if clean_nm and is_script_valid(clean_nm, rule["require_non_ascii"], rule["script_regex"]):
                    trans_rows.append((matched_sid, lc, "wikipedia", clean_nm, 1, 1, f"wiki:{lc}", now))

    with conn:
        conn.executemany(
            """
            INSERT INTO wikipedia_places(
                page_id, en_title, wd_qid, country_code, matched_stable_id,
                match_method, place_type, lat, lon, postal_code, area_code,
                source_category, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(page_id) DO UPDATE SET
                en_title = excluded.en_title,
                wd_qid = COALESCE(excluded.wd_qid, wikipedia_places.wd_qid),
                country_code = COALESCE(NULLIF(excluded.country_code, ''), wikipedia_places.country_code),
                matched_stable_id = COALESCE(excluded.matched_stable_id, wikipedia_places.matched_stable_id),
                match_method = excluded.match_method,
                place_type = excluded.place_type,
                lat = COALESCE(excluded.lat, wikipedia_places.lat),
                lon = COALESCE(excluded.lon, wikipedia_places.lon),
                postal_code = COALESCE(excluded.postal_code, wikipedia_places.postal_code),
                area_code = COALESCE(excluded.area_code, wikipedia_places.area_code),
                source_category = COALESCE(excluded.source_category, wikipedia_places.source_category),
                updated_at = excluded.updated_at
            """,
            wp_rows,
        )
        conn.executemany(
            """
            INSERT INTO wikipedia_place_names(page_id, lang_code, name, wiki_lang)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(page_id, lang_code) DO UPDATE SET
                name = excluded.name,
                wiki_lang = excluded.wiki_lang
            """,
            wp_name_rows,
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
            """
            INSERT INTO pipeline_runs(stage, started_at, finished_at, details_json)
            VALUES ('fetch_wikipedia_places', ?, ?, ?)
            """,
            (now, utc_now(), json.dumps({"places": len(wp_rows), "names": len(wp_name_rows), "translations": len(trans_rows), "stats": stats})),
        )

    print(
        f"Done! wikipedia_places={len(wp_rows)}, wikipedia_place_names={len(wp_name_rows)}, "
        f"translations(wikipedia)={len(trans_rows)}, match_stats={stats}"
    )
    conn.close()


if __name__ == "__main__":
    main()
