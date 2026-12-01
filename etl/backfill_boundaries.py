#!/usr/bin/env python3
"""
Backfill Polygon/MultiPolygon boundaries for WOF Point-only county/region records
and missing countries (`BQ`, `KO`/`XK`, `SJ`) with explicit license gating:

Permissive (No Share-Alike, enabled by default):
  1. Local permissive GeoJSON directory (`--local-backfill-dir`, e.g. IGN Etalab, TIGER, HDX COD-AB)
  2. Natural Earth 10m Admin-0 (`BQ`, `KO`/`XK`, `SJ`) & Admin-1 (`ne_10m_admin_1_states_provinces`, CC0)
  3. geoBoundaries `gbOpen` REST API (`ADM1`/`ADM2`/`ADM3`), strictly enforcing `boundaryLicense`
     against permissive non-Share-Alike licenses (rejecting `ODbL`, `CC BY-SA`, and non-commercial layers)

Optional Share-Alike (disabled by default; toggle via `compliance.source_switches.osm` or `--enable-osm`):
  4. OpenStreetMap Overpass API (`ODbL-1.0`, matched by Wikidata QID)

Also supports `--extract-gaps-from <WOF_DB_OR_TAR>` to build or refresh `wof_boundary_gaps.json`
with point coordinates (`coords: [lon, lat]`), `wd_id`, `gn_id`, and `iso3166_2`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
import unicodedata

import requests
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, mapping, shape
from shapely.ops import polygonize, unary_union
from shapely.strtree import STRtree
from shapely.validation import make_valid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "etl"))
from geojson_stream import features as geojson_features
from stitcher import (
    _sanitize_ring_coords,
    _split_antimeridian_geom,
    check_geometry,
    source_records,
    wof_active,
)

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_GAPS = ROOT / "data" / "wof_raw" / "wof_boundary_gaps.json"
DEFAULT_OUT = ROOT / "data" / "wof_raw" / "supplemental_boundaries.json"
DEFAULT_CACHE = ROOT / "data" / "wof_raw" / ".backfill_cache"

OVERPASS_URLS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
NE_ADMIN0_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/"
    "geojson/ne_10m_admin_0_countries.geojson"
)
NE_ADMIN1_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/"
    "geojson/ne_10m_admin_1_states_provinces.geojson"
)
GEOBOUNDARIES_API_TPL = "https://www.geoboundaries.org/api/current/gbOpen/{iso3}/{adm_level}/"
HEADERS = {"User-Agent": "TerraBound-ETL/0.1.0 (https://github.com/TerraGroups/TerraBound)"}

DEFAULT_ALLOWED_GB_LICENSES = (
    "cc by 4.0",
    "cc-by 4.0",
    "cc-by-4.0",
    "creative commons attribution 4.0",
    "creative commons attribution 3.0 igo",
    "cc by 3.0 igo",
    "cc-by 3.0 igo",
    "cc0",
    "public domain",
    "u.s. government works",
    "us government works",
    "etalab",
    "open government licence",
    "open data commons attribution",
    "odc-by",
    "cc by-igo",
    "cc-by-igo",
    "attribution for intergovernmental organisations",
    "licence ouverte",
    "open licence",
    "creative commons attribution (cc-by)",
)

REJECTED_LICENSE_SUBSTRINGS = (
    "odbl",
    "open database license",
    "by-sa",
    "sharealike",
    "share-alike",
    "non-commercial",
    "noncommercial",
    "by-nc",
    "by-nd",
    "noderivatives",
    "gadm",
    "proprietary",
    "all rights reserved",
)

# Complete ISO 3166-1 alpha-2 -> alpha-3 lookup covering sovereign states and overseas territories
ISO2_TO_ISO3: dict[str, str] = {
    "AD": "AND", "AE": "ARE", "AF": "AFG", "AG": "ATG", "AI": "AIA", "AL": "ALB", "AM": "ARM",
    "AO": "AGO", "AQ": "ATA", "AR": "ARG", "AS": "ASM", "AT": "AUT", "AU": "AUS", "AW": "ABW",
    "AX": "ALA", "AZ": "AZE", "BA": "BIH", "BB": "BRB", "BD": "BGD", "BE": "BEL", "BF": "BFA",
    "BG": "BGR", "BH": "BHR", "BI": "BDI", "BJ": "BEN", "BL": "BLM", "BM": "BMU", "BN": "BRN",
    "BO": "BOL", "BQ": "BES", "BR": "BRA", "BS": "BHS", "BT": "BTN", "BV": "BVT", "BW": "BWA",
    "BY": "BLR", "BZ": "BLZ", "CA": "CAN", "CC": "CCK", "CD": "COD", "CF": "CAF", "CG": "COG",
    "CH": "CHE", "CI": "CIV", "CK": "COK", "CL": "CHL", "CM": "CMR", "CN": "CHN", "CO": "COL",
    "CR": "CRI", "CU": "CUB", "CV": "CPV", "CW": "CUW", "CX": "CXR", "CY": "CYP", "CZ": "CZE",
    "DE": "DEU", "DJ": "DJI", "DK": "DNK", "DM": "DMA", "DO": "DOM", "DZ": "DZA", "EC": "ECU",
    "EE": "EST", "EG": "EGY", "EH": "ESH", "ER": "ERI", "ES": "ESP", "ET": "ETH", "FI": "FIN",
    "FJ": "FJI", "FK": "FLK", "FM": "FSM", "FO": "FRO", "FR": "FRA", "GA": "GAB", "GB": "GBR",
    "GD": "GRD", "GE": "GEO", "GF": "GUF", "GG": "GGY", "GH": "GHA", "GI": "GIB", "GL": "GRL",
    "GM": "GMB", "GN": "GIN", "GP": "GLP", "GQ": "GNQ", "GR": "GRC", "GS": "SGS", "GT": "GTM",
    "GU": "GUM", "GW": "GNB", "GY": "GUY", "HK": "HKG", "HM": "HMD", "HN": "HND", "HR": "HRV",
    "HT": "HTI", "HU": "HUN", "ID": "IDN", "IE": "IRL", "IL": "ISR", "IM": "IMN", "IN": "IND",
    "IO": "IOT", "IQ": "IRQ", "IR": "IRN", "IS": "ISL", "IT": "ITA", "JE": "JEY", "JM": "JAM",
    "JO": "JOR", "JP": "JPN", "KE": "KEN", "KG": "KGZ", "KH": "KHM", "KI": "KIR", "KM": "COM",
    "KN": "KNA", "KO": "XKX", "KP": "PRK", "KR": "KOR", "KW": "KWT", "KY": "CYM", "KZ": "KAZ",
    "LA": "LAO", "LB": "LBN", "LC": "LCA", "LI": "LIE", "LK": "LKA", "LR": "LBR", "LS": "LSO",
    "LT": "LTU", "LU": "LUX", "LV": "LVA", "LY": "LBY", "MA": "MAR", "MC": "MCO", "MD": "MDA",
    "ME": "MNE", "MF": "MAF", "MG": "MDG", "MH": "MHL", "MK": "MKD", "ML": "MLI", "MM": "MMR",
    "MN": "MNG", "MO": "MAC", "MP": "MNP", "MQ": "MTQ", "MR": "MRT", "MS": "MSR", "MT": "MLT",
    "MU": "MUS", "MV": "MDV", "MW": "MWI", "MX": "MEX", "MY": "MYS", "MZ": "MOZ", "NA": "NAM",
    "NC": "NCL", "NE": "NER", "NF": "NFK", "NG": "NGA", "NI": "NIC", "NL": "NLD", "NO": "NOR",
    "NP": "NPL", "NR": "NRU", "NU": "NIU", "NZ": "NZL", "OM": "OMN", "PA": "PAN", "PE": "PER",
    "PF": "PYF", "PG": "PNG", "PH": "PHL", "PK": "PAK", "PL": "POL", "PM": "SPM", "PN": "PCN",
    "PR": "PRI", "PS": "PSE", "PT": "PRT", "PW": "PLW", "PY": "PRY", "QA": "QAT", "RE": "REU",
    "RO": "ROU", "RS": "SRB", "RU": "RUS", "RW": "RWA", "SA": "SAU", "SB": "SLB", "SC": "SYC",
    "SD": "SDN", "SE": "SWE", "SG": "SGP", "SH": "SHN", "SI": "SVN", "SJ": "SJM", "SK": "SVK",
    "SL": "SLE", "SM": "SMR", "SN": "SEN", "SO": "SOM", "SR": "SUR", "SS": "SSD", "ST": "STP",
    "SV": "SLV", "SX": "SXM", "SY": "SYR", "SZ": "SWZ", "TC": "TCA", "TD": "TCD", "TF": "ATF",
    "TG": "TGO", "TH": "THA", "TJ": "TJK", "TK": "TKL", "TL": "TLS", "TM": "TKM", "TN": "TUN",
    "TO": "TON", "TR": "TUR", "TT": "TTO", "TV": "TUV", "TW": "TWN", "TZ": "TZA", "UA": "UKR",
    "UG": "UGA", "UM": "UMI", "US": "USA", "UY": "URY", "UZ": "UZB", "VA": "VAT", "VC": "VCT",
    "VE": "VEN", "VG": "VGB", "VI": "VIR", "VN": "VNM", "VU": "VUT", "WF": "WLF", "WS": "WSM",
    "XK": "XKX", "YE": "YEM", "YT": "MYT", "ZA": "ZAF", "ZM": "ZMB", "ZW": "ZWE",
}

_ADMIN_STRIP_RE = re.compile(
    r"\b(district|municipality|commune|county|province|state|region|mukim|island|atoll|"
    r"council|city|town|parish|prefecture|department|subdistrict|opstina|opština|محافظه|اماره)\b",
    re.I,
)


_ARABIC_FOLD = str.maketrans({"ى": "ي", "ة": "ه", "أ": "ا", "إ": "ا", "آ": "ا"})


def norm_place_name(name: str) -> str:
    s = str(name or "").strip().lower().translate(_ARABIC_FOLD)
    # Fold Latin diacritics (Houaïlou == Houailou) without touching base letters of other scripts
    s = "".join(ch for ch in unicodedata.normalize("NFKD", s) if not unicodedata.combining(ch))
    s = re.sub(r"[-_/(),.]+", " ", s)
    s = _ADMIN_STRIP_RE.sub(" ", s)
    return " ".join(s.split())


def load_etl_config(config_path: Path | None) -> dict[str, Any]:
    if config_path and Path(config_path).is_file():
        return json.loads(Path(config_path).read_text(encoding="utf-8"))
    return {}


def is_osm_enabled(cfg: dict[str, Any], cli_override: bool | None = None) -> bool:
    if cli_override is not None:
        return bool(cli_override)
    compliance = cfg.get("compliance") or {}
    switches = compliance.get("source_switches") or {}
    return bool(switches.get("osm", False))


def is_permissive_gb_license(license_str: str | None, custom_allowed: list[str] | None = None) -> bool:
    """Return True strictly for commercial-friendly, non-Share-Alike licenses."""
    raw = " ".join(str(license_str or "").strip().lower().split())
    if not raw or raw in ("unknown", "none", "null", "n/a"):
        return False
    if any(bad in raw for bad in REJECTED_LICENSE_SUBSTRINGS):
        return False
    allowed = list(DEFAULT_ALLOWED_GB_LICENSES)
    if custom_allowed:
        allowed.extend(" ".join(str(x).strip().lower().split()) for x in custom_allowed if x)
    return any(tok and tok in raw for tok in allowed)


def sanitize_and_validate_polygon(geom_dict: dict[str, Any] | None) -> dict[str, Any] | None:
    """Normalize rings, split antimeridian-crossing polygons, repair topology, and run check_geometry."""
    if not isinstance(geom_dict, dict):
        return None
    gtype = geom_dict.get("type")
    coords = geom_dict.get("coordinates")
    if gtype not in ("Polygon", "MultiPolygon") or not coords:
        return None
    try:
        try:
            check_geometry(geom_dict)
            return geom_dict
        except Exception:
            pass

        polys_raw = [coords] if gtype == "Polygon" else coords
        has_antimeridian = False
        cleaned_polys = []
        for poly in polys_raw:
            if not poly:
                continue
            for ring in poly:
                if any(
                    isinstance(a, (list, tuple))
                    and isinstance(b, (list, tuple))
                    and len(a) >= 2
                    and len(b) >= 2
                    and abs(float(a[0]) - float(b[0])) > 180.0
                    for a, b in zip(ring, ring[1:])
                ):
                    has_antimeridian = True
            rings = [_sanitize_ring_coords(r, unwrap_antimeridian=has_antimeridian) for r in poly]
            rings = [r for r in rings if len(r) >= 4]
            if rings:
                cleaned_polys.append(rings)
        if not cleaned_polys:
            return None

        candidate_dict = (
            {"type": "Polygon", "coordinates": cleaned_polys[0]}
            if len(cleaned_polys) == 1
            else {"type": "MultiPolygon", "coordinates": cleaned_polys}
        )
        geom = shape(candidate_dict)
        if not geom.is_valid:
            geom = make_valid(geom)
        if has_antimeridian:
            geom = _split_antimeridian_geom(geom)
            if geom is None:
                return None
        if geom.geom_type == "GeometryCollection":
            parts = [g for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon") and g.area > 0]
            if not parts:
                return None
            geom = unary_union(parts)
        if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty or geom.area <= 0:
            return None
        out = mapping(geom)
        check_geometry(out)
        return out
    except Exception:
        return None


def extract_wof_gaps(wof_source: Path) -> dict[str, Any]:
    """Scan a WOF SQLite .db or .tar* archive and collect Point-only county/region records."""
    point_records: list[dict[str, Any]] = []
    for record in source_records(wof_source):
        props = record.get("properties") or {}
        if not wof_active(props):
            continue
        pt = props.get("wof:placetype")
        if pt not in ("county", "region"):
            continue
        geom = record.get("geometry") or {}
        gtype = geom.get("type")
        if gtype in ("Polygon", "MultiPolygon"):
            continue
        wid = props.get("wof:id")
        if wid is None:
            continue
        conc = props.get("wof:concordances") or {}
        lon = props.get("geom:longitude") if props.get("geom:longitude") is not None else props.get("lbl:longitude")
        lat = props.get("geom:latitude") if props.get("geom:latitude") is not None else props.get("lbl:latitude")
        if (lon is None or lat is None) and gtype == "Point":
            c = geom.get("coordinates") or []
            if len(c) >= 2:
                lon, lat = c[0], c[1]
        coords = None
        if lon is not None and lat is not None:
            try:
                coords = [float(lon), float(lat)]
            except (TypeError, ValueError):
                coords = None
        iso2_sub = props.get("wof:shortcode") or conc.get("iso:id") or conc.get("hasc:id")
        point_records.append({
            "wof_id": wid,
            "placetype": pt,
            "iso_country": str(props.get("iso:country") or "").upper().strip(),
            "name": str(props.get("wof:name") or props.get("name") or "").strip(),
            "wd_id": conc.get("wd:id"),
            "gn_id": conc.get("gn:id"),
            "iso3166_2": iso2_sub,
            "coords": coords,
        })
    return {"point_records": point_records}


def _extract_feature_keys(props: dict[str, Any]) -> tuple[str | None, str | None, list[str], str | None]:
    """Return (wd_qid, iso_sub, candidate_names, country_iso2_hint) from arbitrary GeoJSON properties."""
    wd = None
    for k in ("wikidata", "wikidataid", "wd_id", "wd", "WIKIDATAID"):
        v = props.get(k)
        if isinstance(v, str) and v.strip().upper().startswith("Q"):
            wd = v.strip().upper()
            break
    iso_sub = None
    for k in ("iso_3166_2", "ISO_3166_2", "shapeISO", "iso", "ISO3166-2", "ADM1_PCODE", "ADM2_PCODE"):
        v = props.get(k)
        if isinstance(v, str) and "-" in v and len(v.strip()) <= 12:
            iso_sub = v.strip().upper()
            break
    names: list[str] = []
    for k in (
        "shapeName", "name", "NAME", "name_en", "NAME_EN", "gn_name",
        "ADM3_EN", "ADM2_EN", "ADM1_EN", "NOM", "NAMELSAD", "name_ar",
    ):
        v = props.get(k)
        if isinstance(v, str) and v.strip() and v.strip() not in names:
            names.append(v.strip())
    cc = None
    for k in ("iso_a2", "ISO_A2", "country_code", "ADM0_A2"):
        v = props.get(k)
        if isinstance(v, str) and len(v.strip()) == 2 and v.strip() != "-99":
            cc = v.strip().upper()
            break
    return wd, iso_sub, names, cc


NEAREST_MATCH_MAX_DEG = 0.05  # ~5 km: atoll centroids often sit in the lagoon, outside every land polygon
NAMED_NEAREST_MAX_DEG = 0.1  # ~11 km when the nearby polygon also carries the record's name
COUNTRY_GUARD_MIN_INSIDE = 0.5
COUNTRY_GUARD_BUFFER_DEG = 0.05


_LEADING_ARTICLE_RE = re.compile(r"^(el|al|le|la|les|the|ad|an|as|ash|at)\s+")


def _names_similar(a: str, b: str, threshold: float = 0.75) -> bool:
    """Loose spelling match for names of a polygon that already contains the record's point
    (transliteration variants such as `matn` / `el metn`)."""
    from difflib import SequenceMatcher

    a2, b2 = _LEADING_ARTICLE_RE.sub("", a), _LEADING_ARTICLE_RE.sub("", b)
    return bool(a2 and b2) and SequenceMatcher(None, a2, b2).ratio() >= threshold


def _geom_signature(geom: Any) -> str:
    return json.dumps(geom, sort_keys=True, separators=(",", ":")) if geom else ""


_COUNTRY_TREE_CACHE: dict[int, tuple[list[str], STRtree]] = {}
# Natural Earth 10m Admin-0 has no standalone polygon for these territories: they are part of the
# sovereign's feature, so a polygon inside the sovereign's shape still counts as "own country".
NE_ADMIN0_FOLDED_INTO = {"GP": "FR", "MQ": "FR", "GF": "FR", "RE": "FR", "YT": "FR", "BQ": "NL", "SJ": "NO"}


def _mostly_inside_country(geom: dict[str, Any], cc: str, country_shapes: dict[str, Any] | None) -> bool:
    """False only when `geom` lies mostly inside a *different* country than `cc`.

    Catches WOF records whose `iso:country` disagrees with their coordinates (e.g. a Croatian
    municipality tagged `ME`). Polygons outside every Natural Earth shape — small atolls that
    Natural Earth 10m omits — pass, as do polygons mostly inside their own country.
    """
    if not country_shapes or not cc:
        return True
    try:
        poly = shape(geom)
        if poly.area <= 0:
            return False
        own_codes = {cc, NE_ADMIN0_FOLDED_INTO.get(cc, cc)}
        for code in own_codes:
            own = country_shapes.get(code)
            if own is not None and poly.intersection(own).area / poly.area >= COUNTRY_GUARD_MIN_INSIDE:
                return True
        key = id(country_shapes)
        if key not in _COUNTRY_TREE_CACHE:
            names = list(country_shapes)
            _COUNTRY_TREE_CACHE[key] = (names, STRtree([country_shapes[n] for n in names]))
        names, tree = _COUNTRY_TREE_CACHE[key]
        for i in tree.query(poly):
            other = names[int(i)]
            if other not in own_codes and poly.intersection(country_shapes[other]).area / poly.area >= COUNTRY_GUARD_MIN_INSIDE:
                return False
        return True
    except Exception:
        return False


def _name_matches(rec_nm: str, f_names: set[str]) -> bool:
    """Record name equals, contains, is contained in, or is similar to one of the feature names."""
    return bool(rec_nm) and any(rec_nm == fn or rec_nm in fn or fn in rec_nm or _names_similar(rec_nm, fn) for fn in f_names)


def _nearest_feature_index(
    rec: dict[str, Any],
    tree: STRtree,
    geoms: list[Any],
    valid_feats: list[Any],
    *,
    max_deg: float,
    named_max_deg: float = NAMED_NEAREST_MAX_DEG,
) -> int | None:
    """Nearest polygon for a point outside every polygon (lagoon / offshore centroid).

    A polygon whose name equals or is similar to the record's wins within `named_max_deg`; otherwise
    the nearest polygon within `max_deg` (pass `max_deg=0` to allow named matches only).
    """
    coords = rec.get("coords")
    if not (isinstance(coords, (list, tuple)) and len(coords) >= 2 and coords[0] is not None and coords[1] is not None):
        return None
    pt = Point(float(coords[0]), float(coords[1]))
    rec_cc = str(rec.get("iso_country") or "").upper()
    rec_nm = norm_place_name(rec.get("name") or "")
    best_named, best_named_d = None, named_max_deg
    best, best_d = None, max_deg
    for idx in tree.query(pt.buffer(max(max_deg, named_max_deg))):
        f_cc = valid_feats[idx][5]
        if f_cc and rec_cc and f_cc != rec_cc:
            continue
        d = geoms[idx].distance(pt)
        # Exact or fuzzy names only: substring matches ("Tarawa" in "North Tarawa") are too loose off-polygon
        if d <= best_named_d and rec_nm and any(rec_nm == fn or _names_similar(rec_nm, fn) for fn in valid_feats[idx][4]):
            best_named, best_named_d = int(idx), d
        if max_deg > 0 and d <= best_d:
            best, best_d = int(idx), d
    return best_named if best_named is not None else best


def ne_admin0_code(props: dict[str, Any]) -> str | None:
    """ISO 3166-1 alpha-2 for a Natural Earth Admin-0 feature (handles `-99` placeholders such as Kosovo)."""
    for key in ("ISO_A2_EH", "ISO_A2", "WB_A2"):
        v = str(props.get(key) or "").upper().strip()
        if len(v) == 2 and v.isalpha():
            return v
    return None


def build_country_shapes(admin0_features: list[dict[str, Any]], buffer_deg: float = COUNTRY_GUARD_BUFFER_DEG) -> dict[str, Any]:
    """Buffered Natural Earth Admin-0 shapes keyed by ISO 3166-1 alpha-2."""
    shapes: dict[str, list[Any]] = {}
    for feat in admin0_features:
        cc = ne_admin0_code(feat.get("properties") or {})
        geom = feat.get("geometry")
        if not cc or not geom:
            continue
        try:
            g = shape(geom)
            if not g.is_valid:
                g = make_valid(g)
            shapes.setdefault(cc, []).append(g)
        except Exception:
            continue
    # Simplify well below the buffer width first (buffering full-resolution 10m coastlines is slow),
    # but keep islets whose simplified form collapses or shrinks: atolls must still infer a country.
    tol = buffer_deg / 5

    def _prep(g: Any) -> Any:
        out = []
        for poly in getattr(g, "geoms", [g]):
            simp = poly.simplify(tol)
            out.append(poly if simp.is_empty or simp.area < 0.5 * poly.area else simp)
        return unary_union(out)

    return {cc: _prep(unary_union(parts)).buffer(buffer_deg) for cc, parts in shapes.items()}


def infer_missing_countries(
    point_records: list[dict[str, Any]],
    country_shapes: dict[str, Any],
    *,
    max_deg: float = 0.25,
) -> int:
    """Fill empty `iso_country` from coordinates (Natural Earth Admin-0, CC0) and mark `iso_country_inferred`.

    A point inside buffered countries goes to the one it lies deepest inside (buffers of neighbours
    such as `VI`/`VG` overlap near the border); otherwise the nearest country within `max_deg`.
    """
    names = list(country_shapes)
    if not names:
        return 0
    tree = STRtree([country_shapes[c] for c in names])
    filled = 0
    for rec in point_records:
        if str(rec.get("iso_country") or "").strip():
            continue
        coords = rec.get("coords")
        if not (isinstance(coords, (list, tuple)) and len(coords) >= 2 and coords[0] is not None and coords[1] is not None):
            continue
        pt = Point(float(coords[0]), float(coords[1]))
        inside = [names[int(i)] for i in tree.query(pt) if country_shapes[names[int(i)]].covers(pt)]
        cc = max(inside, key=lambda c: country_shapes[c].boundary.distance(pt)) if inside else None
        if cc is None:
            best_d = max_deg
            for i in tree.query(pt.buffer(max_deg)):
                d = country_shapes[names[int(i)]].distance(pt)
                if d <= best_d:
                    cc, best_d = names[int(i)], d
        if cc:
            rec["iso_country"] = cc
            rec["iso_country_inferred"] = True
            filled += 1
    return filled


def match_features_to_point_records(
    point_records: list[dict[str, Any]],
    features: list[dict[str, Any]],
    by_wof_id: dict[str, Any],
    *,
    source_tag: str,
    license_tag: str,
    target_placetypes: set[str],
    fixed_country: str | None = None,
    country_shapes: dict[str, Any] | None = None,
    excluded_countries: set[str] | None = None,
    curated: bool = False,
    allow_spatial: bool = True,
    only_inferred: bool = False,
) -> int:
    """Match validated permissive polygon features to unmatched WOF `point_records`.

    Guards: a polygon is never assigned to two records; a polygon must lie mostly inside the
    record's country (`country_shapes`, from Natural Earth Admin-0); records whose country was
    only inferred from coordinates need a Wikidata / ISO / name match unless the source is a
    `curated` per-country file, which also allows a nearest-polygon match for lagoon points.
    """
    excl = {c.upper() for c in (excluded_countries or set())}
    pending = [
        rec
        for rec in point_records
        if str(rec["wof_id"]) not in by_wof_id
        and rec.get("placetype") in target_placetypes
        and str(rec.get("iso_country") or "").upper() not in excl
        and (not only_inferred or rec.get("iso_country_inferred"))
        and (fixed_country is None or str(rec.get("iso_country") or "").upper() == fixed_country)
    ]
    if not pending or not features:
        return 0

    valid_feats: list[tuple[dict[str, Any], Any, str | None, str | None, set[str], str | None]] = []
    for feat in features:
        geom_clean = sanitize_and_validate_polygon(feat.get("geometry"))
        if not geom_clean:
            continue
        props = feat.get("properties") or {}
        wd, iso_sub, raw_names, cc_hint = _extract_feature_keys(props)
        norm_names = {norm_place_name(n) for n in raw_names if norm_place_name(n)}
        valid_feats.append((geom_clean, shape(geom_clean), wd, iso_sub, norm_names, fixed_country or cc_hint))

    if not valid_feats:
        return 0

    by_wd: dict[str, dict[str, Any]] = {}
    by_iso: dict[str, dict[str, Any]] = {}
    by_cc_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    geoms = []
    for geom_clean, shp, wd, iso_sub, norm_names, cc in valid_feats:
        geoms.append(shp)
        if wd and wd not in by_wd:
            by_wd[wd] = geom_clean
        if iso_sub and iso_sub not in by_iso:
            by_iso[iso_sub] = geom_clean
        if cc:
            for nm in norm_names:
                by_cc_name.setdefault((cc, nm), []).append(geom_clean)

    tree = STRtree(geoms)
    # Count how many pending point_records fall inside each polygon index so 1-to-1 PIP containment is unambiguous
    poly_hit_counts: dict[int, int] = {}
    rec_pip_candidates: dict[str, list[int]] = {}
    for rec in pending:
        coords = rec.get("coords")
        if isinstance(coords, (list, tuple)) and len(coords) >= 2 and coords[0] is not None and coords[1] is not None:
            pt = Point(float(coords[0]), float(coords[1]))
            rec_cc = str(rec.get("iso_country") or "").upper()
            hits = []
            for idx in tree.query(pt):
                f_cc = valid_feats[idx][5]
                if f_cc and rec_cc and f_cc != rec_cc:
                    continue
                if geoms[idx].covers(pt):
                    hits.append(int(idx))
                    poly_hit_counts[int(idx)] = poly_hit_counts.get(int(idx), 0) + 1
            if hits:
                rec_pip_candidates[str(rec["wof_id"])] = hits

    used_geoms = {_geom_signature(v.get("geometry")) for v in by_wof_id.values() if isinstance(v, dict)}

    def _usable(geom: Any, rec_cc: str) -> bool:
        if _geom_signature(geom) in used_geoms:
            return False
        return _mostly_inside_country(geom, rec_cc, country_shapes)

    matched = 0
    for rec in pending:
        wid = str(rec["wof_id"])
        if wid in by_wof_id:
            continue
        inferred = bool(rec.get("iso_country_inferred"))
        allow_spatial_only = allow_spatial and (curated or not inferred)
        rec_cc = str(rec.get("iso_country") or "").upper()
        rec_wd = str(rec.get("wd_id") or "").strip().upper()
        rec_iso = str(rec.get("iso3166_2") or "").strip().upper()
        rec_nm = norm_place_name(rec.get("name") or "")

        candidates: list[tuple[Any, str]] = []
        if rec_wd and rec_wd in by_wd:
            candidates.append((by_wd[rec_wd], "wd_id"))
        if rec_iso and rec_iso in by_iso:
            candidates.append((by_iso[rec_iso], "iso3166_2"))
        if rec_cc and rec_nm and len(by_cc_name.get((rec_cc, rec_nm), [])) == 1:
            candidates.append((by_cc_name[(rec_cc, rec_nm)][0], "name"))
        hits = rec_pip_candidates.get(wid, [])
        # Prefer a containing polygon whose normalized name matches or shares a stem
        for idx in (hits if allow_spatial else []):
            if _name_matches(rec_nm, valid_feats[idx][4]):
                candidates.append((valid_feats[idx][0], "spatial_pip_name"))
                break
        if allow_spatial_only and len(hits) == 1 and poly_hit_counts.get(hits[0], 0) == 1:
            # Unique 1-to-1 point-in-polygon containment (single polygon hit containing only this point)
            candidates.append((valid_feats[hits[0]][0], "spatial_pip_unique"))
        if allow_spatial and not hits:
            # Offshore / lagoon centroid: a nearby polygon with the record's name for any source; the
            # plain nearest polygon only for curated per-country files
            near = _nearest_feature_index(rec, tree, geoms, valid_feats, max_deg=NEAREST_MATCH_MAX_DEG if curated else 0)
            if near is not None:
                candidates.append((valid_feats[near][0], "spatial_nearest"))

        chosen_geom = None
        match_via = None
        for geom, via in candidates:
            if _usable(geom, rec_cc):
                chosen_geom, match_via = geom, via
                break

        if chosen_geom is not None:
            used_geoms.add(_geom_signature(chosen_geom))
            by_wof_id[wid] = {
                "wof_id": rec["wof_id"],
                "placetype": rec["placetype"],
                "iso_country": rec_cc,
                "name": rec.get("name") or "",
                "source": source_tag,
                "license": license_tag,
                "match_method": match_via,
                "geometry": chosen_geom,
            }
            if inferred:
                by_wof_id[wid]["iso_country_inferred"] = True
            matched += 1
    return matched


LOCAL_MANIFEST_NAME = "sources.json"


def claim_country_by_named_feature(
    point_records: list[dict[str, Any]],
    features: list[dict[str, Any]],
    cc: str,
    *,
    max_deg: float = NAMED_NEAREST_MAX_DEG,
) -> int:
    """Assign `cc` to records with an empty or coordinate-inferred country when a curated `cc` file has a
    polygon carrying the record's name within `max_deg`.

    WOF centroids of small islands can sit closer to a neighbour (St John points near the BVI) or on
    atolls Natural Earth 10m omits (Kwajalein); a same-named polygon in a per-country file is stronger
    evidence than Natural Earth proximity.
    """
    named: list[tuple[Any, set[str]]] = []
    for feat in features:
        geom = feat.get("geometry")
        if not geom:
            continue
        _, _, raw_names, _ = _extract_feature_keys(feat.get("properties") or {})
        names = {norm_place_name(n) for n in raw_names if norm_place_name(n)}
        if names:
            named.append((shape(geom), names))
    claimed = 0
    for rec in point_records:
        if str(rec.get("iso_country") or "").strip() and not rec.get("iso_country_inferred"):
            continue
        coords = rec.get("coords")
        rec_nm = norm_place_name(rec.get("name") or "")
        if not rec_nm or not (isinstance(coords, (list, tuple)) and len(coords) >= 2 and coords[0] is not None and coords[1] is not None):
            continue
        pt = Point(float(coords[0]), float(coords[1]))
        if any(rec_nm in names and g.distance(pt) <= max_deg for g, names in named):
            if str(rec.get("iso_country") or "").upper() != cc:
                rec["iso_country"] = cc
                rec["iso_country_inferred"] = True
                claimed += 1
    return claimed


def backfill_from_local_dir(
    local_dir: Path,
    point_records: list[dict[str, Any]],
    by_wof_id: dict[str, Any],
    *,
    country_shapes: dict[str, Any] | None = None,
    excluded_countries: set[str] | None = None,
    allowed_licenses: list[str] | None = None,
) -> int:
    """Ingest local permissive GeoJSON files (`<ISO2>_adm1|adm2|adm3.geojson` or `<ISO2>.geojson`).

    An optional `sources.json` manifest (written by `fetch_permissive_boundaries.py`) maps each file to
    its `license`, `source`, and `placetypes`; files whose manifest license fails the permissive gate are
    skipped. Files without a manifest entry are treated as user-verified (`local_verified_permissive`).
    """
    if not local_dir or not local_dir.is_dir():
        return 0
    manifest_path = local_dir / LOCAL_MANIFEST_NAME
    manifest: dict[str, Any] = {}
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")).get("files") or {}
    total = 0
    for gj in sorted(local_dir.glob("*.geojson")):
        stem = gj.stem.upper()
        parts = stem.split("_", 1)
        cc = parts[0] if len(parts[0]) == 2 else None
        lvl_tag = parts[1] if len(parts) > 1 else ""
        meta = manifest.get(gj.name) or {}
        lic = str(meta.get("license") or "local_verified_permissive")
        if meta and not is_permissive_gb_license(lic, allowed_licenses):
            print(f"  [Local SKIP] {gj.name} rejected due to license: {lic!r}")
            continue
        if meta.get("placetypes"):
            ptypes = set(meta["placetypes"])
        elif "ADM1" in lvl_tag or "PROVINCE" in lvl_tag or "REGION" in lvl_tag:
            ptypes = {"region"}
        elif any(t in lvl_tag for t in ("ADM2", "ADM3", "COUNTY", "DISTRICT")):
            ptypes = {"county"}
        else:
            ptypes = {"region", "county"}
        feats = list(geojson_features(gj))
        if cc:
            claim_country_by_named_feature(point_records, feats, cc)
        hits = match_features_to_point_records(
            point_records,
            feats,
            by_wof_id,
            source_tag=f"local_permissive:{meta.get('source') or gj.name}",
            license_tag=lic,
            target_placetypes=ptypes,
            fixed_country=cc,
            country_shapes=country_shapes,
            excluded_countries=excluded_countries,
            curated=True,
        )
        if hits:
            print(f"  [Local OK] {gj.name} ({lic}): +{hits} polygons")
        total += hits
    return total


class CachingSession:
    """`requests.Session` stand-in that stores successful GET bodies under `cache_dir`.

    Natural Earth and geoBoundaries layers are tens of MB each; caching them makes `--rebuild`
    iterations take minutes instead of most of an hour. Delete the directory to refresh.
    """

    class _Resp:
        def __init__(self, status_code: int, content: bytes) -> None:
            self.status_code = status_code
            self.content = content

        def json(self) -> Any:
            return json.loads(self.content.decode("utf-8"))

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._sess = requests.Session()

    def get(self, url: str, **kwargs: Any) -> Any:
        import hashlib

        key = hashlib.sha256(json.dumps([url, kwargs.get("params")], sort_keys=True).encode("utf-8")).hexdigest()
        path = self.cache_dir / key
        if path.is_file():
            return self._Resp(200, path.read_bytes())
        resp = self._sess.get(url, **kwargs)
        if resp.status_code == 200:
            path.write_bytes(resp.content)
        return self._Resp(resp.status_code, resp.content)


def fetch_ne_admin0(session: requests.Session | None = None) -> list[dict[str, Any]]:
    """Download Natural Earth 10m Admin-0 countries (CC0); empty list on failure."""
    sess = session or requests.Session()
    try:
        r = sess.get(NE_ADMIN0_URL, headers=HEADERS, timeout=120)
        if r.status_code == 200:
            return r.json().get("features") or []
    except Exception as exc:
        print(f"Warning: Natural Earth Admin-0 fetch failed: {exc}")
    return []


def backfill_from_natural_earth(
    point_records: list[dict[str, Any]],
    by_wof_id: dict[str, Any],
    by_country: dict[str, Any],
    session: requests.Session | None = None,
    *,
    admin0_features: list[dict[str, Any]] | None = None,
    country_shapes: dict[str, Any] | None = None,
    excluded_countries: set[str] | None = None,
) -> tuple[int, int]:
    """Natural Earth 10m (CC0): Admin-0 for `KO`/`XK` (plus `BQ`/`SJ` if ever published) and Admin-1 for gaps.

    Admin-1 fills `region` gaps (spatial matching allowed) and, for records whose country WOF left
    empty, `county` gaps whose name or Wikidata ID matches an Admin-1 unit exactly (e.g. an emirate
    recorded as a WOF county).
    """
    sess = session or requests.Session()
    added_countries = 0
    added_regions = 0

    need_countries = {"BQ", "KO", "XK", "SJ"} - set(by_country.keys())
    if need_countries:
        print(f"[Natural Earth CC0] Admin-0 for {sorted(need_countries)}...")
        try:
            if admin0_features is None:
                admin0_features = fetch_ne_admin0(sess)
            if admin0_features:
                for feat in admin0_features:
                    props = feat.get("properties") or {}
                    iso2 = str(props.get("ISO_A2") or "").upper().strip()
                    iso2_eh = str(props.get("ISO_A2_EH") or "").upper().strip()
                    wb2 = str(props.get("WB_A2") or "").upper().strip()
                    adm0 = str(props.get("ADM0_A3") or "").upper().strip()
                    target_cc = None
                    # Kosovo first: NE tags it ISO_A2_EH="XK", which would otherwise skip the `KO` alias.
                    if adm0 == "KOS" and ("KO" in need_countries or "XK" in need_countries):
                        for k_cc in ("KO", "XK"):
                            if k_cc in need_countries:
                                clean_g = sanitize_and_validate_polygon(feat.get("geometry"))
                                if clean_g:
                                    by_country[k_cc] = {
                                        "iso_country": k_cc,
                                        "name": props.get("NAME") or k_cc,
                                        "source": "natural_earth_10m",
                                        "license": "CC0-1.0",
                                        "geometry": clean_g,
                                    }
                                    added_countries += 1
                        continue
                    if iso2 in need_countries:
                        target_cc = iso2
                    elif iso2_eh in need_countries:
                        target_cc = iso2_eh
                    elif wb2 in need_countries:
                        target_cc = wb2
                    elif adm0 == "SJM" and "SJ" in need_countries:
                        target_cc = "SJ"
                    elif adm0 == "BES" and "BQ" in need_countries:
                        target_cc = "BQ"
                    if target_cc and feat.get("geometry"):
                        clean_g = sanitize_and_validate_polygon(feat["geometry"])
                        if clean_g:
                            by_country[target_cc] = {
                                "iso_country": target_cc,
                                "name": props.get("NAME") or target_cc,
                                "source": "natural_earth_10m",
                                "license": "CC0-1.0",
                                "geometry": clean_g,
                            }
                            added_countries += 1
        except Exception as exc:
            print(f"Warning: Natural Earth Admin-0 fetch failed: {exc}")

    has_unmatched = any(
        rec.get("placetype") in ("region", "county") and str(rec["wof_id"]) not in by_wof_id
        for rec in point_records
    )
    if has_unmatched:
        print("[Natural Earth CC0] Fetching 10m Admin-1 for Point-only region/county records...")
        try:
            r = sess.get(NE_ADMIN1_URL, headers=HEADERS, timeout=120)
            if r.status_code == 200:
                ne1_feats = r.json().get("features") or []
                common = dict(
                    source_tag="natural_earth_10m_admin1",
                    license_tag="CC0-1.0",
                    country_shapes=country_shapes,
                    excluded_countries=excluded_countries,
                )
                added_regions = match_features_to_point_records(
                    point_records, ne1_feats, by_wof_id, target_placetypes={"region"}, **common
                )
                # Counties only when WOF lacked the country (territories such as an emirate tagged `county`),
                # and only on an exact name / Wikidata match: elsewhere a county sharing its region's name
                # (a constituency called after its district) must not inherit the whole region polygon.
                added_regions += match_features_to_point_records(
                    point_records, ne1_feats, by_wof_id, target_placetypes={"county"},
                    allow_spatial=False, only_inferred=True, **common
                )
        except Exception as exc:
            print(f"Warning: Natural Earth Admin-1 fetch failed: {exc}")

    return added_countries, added_regions


def backfill_from_geoboundaries(
    point_records: list[dict[str, Any]],
    by_wof_id: dict[str, Any],
    *,
    allowed_licenses: list[str] | None = None,
    excluded_countries: set[str] | None = None,
    session: requests.Session | None = None,
    country_shapes: dict[str, Any] | None = None,
) -> dict[str, int]:
    """Query geoBoundaries `gbOpen` for remaining Point-only gaps, enforcing permissive license gate."""
    sess = session or requests.Session()
    excl = {c.upper() for c in (excluded_countries or set())}
    stats = {"matched": 0, "skipped_license": 0, "queried_layers": 0}

    # Group remaining unmatched gaps by (iso_country, placetype)
    country_needs: dict[str, set[str]] = {}
    for rec in point_records:
        wid = str(rec["wof_id"])
        cc = str(rec.get("iso_country") or "").upper().strip()
        pt = rec.get("placetype")
        if wid in by_wof_id or not cc or cc in excl or cc not in ISO2_TO_ISO3:
            continue
        if pt in ("region", "county"):
            country_needs.setdefault(cc, set()).add(pt)

    for cc in sorted(country_needs):
        iso3 = ISO2_TO_ISO3[cc]
        needs = country_needs[cc]
        adm_tiers: list[tuple[str, set[str]]] = []
        if "region" in needs:
            adm_tiers.append(("ADM1", {"region"}))
        if "county" in needs:
            # Countries differ on whether WOF `county` maps to ADM2 (districts/municipalities) or ADM3 (mukims/communes)
            adm_tiers.append(("ADM3", {"county"}))
            adm_tiers.append(("ADM2", {"county"}))

        for adm_level, target_pts in adm_tiers:
            still_missing = any(
                str(r["wof_id"]) not in by_wof_id
                and str(r.get("iso_country") or "").upper() == cc
                and r.get("placetype") in target_pts
                for r in point_records
            )
            if not still_missing:
                continue
            meta_url = GEOBOUNDARIES_API_TPL.format(iso3=iso3, adm_level=adm_level)
            stats["queried_layers"] += 1
            try:
                resp = sess.get(meta_url, headers=HEADERS, timeout=30)
                if resp.status_code != 200:
                    continue
                meta_obj = resp.json()
                if isinstance(meta_obj, list):
                    meta_obj = meta_obj[0] if meta_obj else {}
                if not isinstance(meta_obj, dict):
                    continue
                lic = str(meta_obj.get("boundaryLicense") or "").strip()
                if not is_permissive_gb_license(lic, allowed_licenses):
                    print(f"  [geoBoundaries SKIP] {cc} ({iso3} {adm_level}) rejected due to license: {lic!r}")
                    stats["skipped_license"] += 1
                    continue
                gj_url = meta_obj.get("gjDownloadURL") or meta_obj.get("simplifiedGeometryGeoJSON")
                if not gj_url:
                    continue
                gj_resp = sess.get(gj_url, headers=HEADERS, timeout=90)
                if gj_resp.status_code != 200:
                    continue
                gj_data = gj_resp.json()
                gb_id = meta_obj.get("boundaryID") or f"{iso3}-{adm_level}"
                hits = match_features_to_point_records(
                    point_records,
                    gj_data.get("features") or [],
                    by_wof_id,
                    source_tag=f"geoboundaries:{gb_id}",
                    license_tag=lic,
                    target_placetypes=target_pts,
                    fixed_country=cc,
                    country_shapes=country_shapes,
                    excluded_countries=excl,
                )
                if hits:
                    print(f"  [geoBoundaries OK] {cc} ({iso3} {adm_level}, {lic}): +{hits} polygons")
                    stats["matched"] += hits
            except Exception as exc:
                print(f"  [geoBoundaries WARN] {cc} ({iso3} {adm_level}): {exc}")
            time.sleep(0.3)

    return stats


def _overpass_query(ql: str) -> dict[str, Any]:
    for attempt in range(1, 4):
        for url in OVERPASS_URLS:
            try:
                r = requests.post(url, data={"data": ql}, headers=HEADERS, timeout=60)
                if r.status_code == 200:
                    return r.json()
                if r.status_code in (429, 502, 503, 504):
                    time.sleep(2 * attempt)
            except Exception:
                time.sleep(1.5 * attempt)
    return {}


def _relation_to_geom(el: dict[str, Any]) -> dict[str, Any] | None:
    members = el.get("members") or []
    outer_lines = []
    inner_lines = []
    for m in members:
        if m.get("type") != "way":
            continue
        pts = [(g["lon"], g["lat"]) for g in (m.get("geometry") or []) if "lon" in g and "lat" in g]
        if len(pts) < 2:
            continue
        role = m.get("role") or "outer"
        line = LineString(pts)
        if role == "inner":
            inner_lines.append(line)
        else:
            outer_lines.append(line)
    if not outer_lines:
        return None
    outer_polys = list(polygonize(outer_lines))
    if not outer_polys:
        return None
    geom = unary_union(outer_polys)
    if inner_lines:
        inner_polys = list(polygonize(inner_lines))
        if inner_polys:
            geom = geom.difference(unary_union(inner_polys))
    if geom.is_empty or geom.area <= 0:
        return None
    if not geom.is_valid:
        geom = make_valid(geom)
    if geom.geom_type == "GeometryCollection":
        polys = [g for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon") and g.area > 0]
        if not polys:
            return None
        geom = unary_union(polys)
    if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty or geom.area <= 0:
        return None
    return sanitize_and_validate_polygon(mapping(geom))


def backfill_from_osm_overpass(
    point_records: list[dict[str, Any]],
    by_wof_id: dict[str, Any],
    *,
    batch_size: int = 30,
    excluded_countries: set[str] | None = None,
) -> int:
    """Optional ODbL-1.0 OSM Overpass backfill (only invoked when OSM switch is enabled)."""
    excl = {c.upper() for c in (excluded_countries or set())}
    qid_to_recs: dict[str, list[dict[str, Any]]] = {}
    for rec in point_records:
        wid = str(rec["wof_id"])
        cc = str(rec.get("iso_country") or "").upper().strip()
        qid = rec.get("wd_id")
        if qid and wid not in by_wof_id and cc not in excl:
            qid_to_recs.setdefault(str(qid), []).append(rec)

    qids = sorted(qid_to_recs)
    if not qids:
        return 0
    print(f"[OSM Overpass ODbL-1.0] Querying {len(qids)} Wikidata QIDs (batches of {batch_size})...")
    matched_osm = 0
    for i in range(0, len(qids), batch_size):
        batch = qids[i : i + batch_size]
        regex = "|".join(batch)
        ql = f'[out:json][timeout:60];relation["boundary"="administrative"]["wikidata"~"^({regex})$"];out geom;'
        data = _overpass_query(ql)
        for el in data.get("elements") or []:
            qid = (el.get("tags") or {}).get("wikidata")
            if not qid or qid not in qid_to_recs:
                continue
            geo = _relation_to_geom(el)
            if not geo:
                continue
            for rec in qid_to_recs[qid]:
                by_wof_id[str(rec["wof_id"])] = {
                    "wof_id": rec["wof_id"],
                    "placetype": rec["placetype"],
                    "iso_country": rec["iso_country"],
                    "name": rec["name"],
                    "source": f"osm:relation/{el['id']}",
                    "license": "ODbL-1.0",
                    "geometry": geo,
                }
                matched_osm += 1
        print(f"  Batch {i // batch_size + 1}/{(len(qids) + batch_size - 1) // batch_size}: matched={matched_osm}")
        time.sleep(1.0)
    return matched_osm


def purge_osm_entries(by_wof_id: dict[str, Any], by_country: dict[str, Any]) -> int:
    """Remove any `osm:*` or `ODbL*` entries from supplemental boundary dictionaries."""
    removed = 0
    for store in (by_wof_id, by_country):
        drop_keys = [
            k
            for k, v in store.items()
            if isinstance(v, dict)
            and (
                str(v.get("source") or "").lower().startswith("osm:")
                or "odbl" in str(v.get("license") or "").lower()
            )
        ]
        for k in drop_keys:
            del store[k]
            removed += 1
    return removed


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="ETL config JSON path")
    parser.add_argument("--gaps", type=Path, default=DEFAULT_GAPS, help="WOF Point-only gaps JSON")
    parser.add_argument("--extract-gaps-from", type=Path, help="Optional WOF .db or .tar* archive to extract/refresh --gaps first")
    parser.add_argument("--local-backfill-dir", type=Path, help="Optional local permissive GeoJSON directory (<ISO2>_adm1|adm2|adm3.geojson)")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--batch-size", type=int, default=30)

    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="osm_override", action="store_const", const=True, help="Enable optional ODbL-1.0 OSM Overpass backfill")
    osm_grp.add_argument("--disable-osm", dest="osm_override", action="store_const", const=False, help="Disable ODbL-1.0 OSM Overpass backfill")

    gb_grp = parser.add_mutually_exclusive_group()
    gb_grp.add_argument("--enable-geoboundaries", dest="gb_override", action="store_const", const=True, help="Enable permissive geoBoundaries gbOpen backfill")
    gb_grp.add_argument("--disable-geoboundaries", dest="gb_override", action="store_const", const=False, help="Disable geoBoundaries gbOpen backfill")

    ne_grp = parser.add_mutually_exclusive_group()
    ne_grp.add_argument("--enable-natural-earth", dest="ne_override", action="store_const", const=True, help="Enable Natural Earth 10m CC0 Admin-0/Admin-1 backfill")
    ne_grp.add_argument("--disable-natural-earth", dest="ne_override", action="store_const", const=False, help="Disable Natural Earth 10m backfill")

    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE, help="Cache for downloaded Natural Earth / geoBoundaries layers (delete to refresh)")
    parser.add_argument("--no-cache", action="store_true", help="Always download Natural Earth / geoBoundaries layers")
    parser.add_argument("--rebuild", action="store_true", help="Ignore the existing --output and rebuild every entry from the enabled sources")
    parser.add_argument("--purge-osm", action="store_true", help="Strip existing `osm:*` / `ODbL` entries from --output before saving (implied when OSM is disabled)")
    args = parser.parse_args()

    cfg = load_etl_config(args.config)
    compliance = cfg.get("compliance") or {}
    excluded = {str(c).upper() for c in (compliance.get("mandatory_excluded_countries") or [])}
    perm_cfg = compliance.get("permissive_backfill") or {}

    use_osm = is_osm_enabled(cfg, args.osm_override)
    use_ne = bool(perm_cfg.get("enable_natural_earth", True)) if args.ne_override is None else bool(args.ne_override)
    use_gb = bool(perm_cfg.get("enable_geoboundaries", True)) if args.gb_override is None else bool(args.gb_override)
    allowed_gb_licenses = perm_cfg.get("allowed_geoboundaries_licenses")

    if args.extract_gaps_from:
        print(f"Extracting Point-only WOF records from {args.extract_gaps_from}...")
        gaps_payload = extract_wof_gaps(args.extract_gaps_from)
        args.gaps.parent.mkdir(parents=True, exist_ok=True)
        args.gaps.write_text(json.dumps(gaps_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"Wrote {len(gaps_payload['point_records'])} Point-only records -> {args.gaps}")

    gaps = json.loads(args.gaps.read_text(encoding="utf-8")) if args.gaps.is_file() else {"point_records": []}
    point_records = gaps.get("point_records") or []

    existing: dict[str, Any] = {}
    if args.output.is_file() and not args.rebuild:
        existing = json.loads(args.output.read_text(encoding="utf-8"))

    by_wof_id: dict[str, Any] = dict(existing.get("by_wof_id") or {})
    by_country: dict[str, Any] = dict(existing.get("by_country") or {})

    # With the ODbL switch off, existing OSM entries would block permissive sources (every stage skips
    # already-filled wof_ids) and are dropped by stitcher.py anyway, so always purge them.
    if args.purge_osm or not use_osm:
        purged = purge_osm_entries(by_wof_id, by_country)
        if purged:
            print(f"Purged {purged} existing OSM/ODbL records from {args.output}")

    # 0. Natural Earth Admin-0 (CC0): infer empty `iso_country` and guard against cross-country matches
    http = requests.Session() if args.no_cache else CachingSession(args.cache_dir)
    admin0_features: list[dict[str, Any]] = fetch_ne_admin0(http) if use_ne else []
    country_shapes = build_country_shapes(admin0_features) if admin0_features else {}
    if country_shapes:
        inferred = infer_missing_countries(point_records, country_shapes)
        print(f"[Natural Earth CC0] Inferred iso_country for {inferred} records with an empty WOF country")

    # 1. Local permissive GeoJSON directory (air-gapped / national open data portals)
    if args.local_backfill_dir:
        local_hits = backfill_from_local_dir(
            args.local_backfill_dir,
            point_records,
            by_wof_id,
            country_shapes=country_shapes,
            excluded_countries=excluded,
            allowed_licenses=allowed_gb_licenses,
        )
        print(f"[Local Permissive Dir] Matched +{local_hits} records from {args.local_backfill_dir}")

    # 2. Natural Earth 10m Admin-0 & Admin-1 (CC0)
    if use_ne:
        ne_c, ne_r = backfill_from_natural_earth(
            point_records,
            by_wof_id,
            by_country,
            session=http,
            admin0_features=admin0_features,
            country_shapes=country_shapes,
            excluded_countries=excluded,
        )
        print(f"[Natural Earth CC0] Added +{ne_c} Admin-0 countries, +{ne_r} Admin-1 regions/counties")

    # 3. geoBoundaries gbOpen REST API (strictly license-gated to CC BY 4.0 / CC0 / Public Domain)
    if use_gb:
        gb_stats = backfill_from_geoboundaries(
            point_records,
            by_wof_id,
            allowed_licenses=allowed_gb_licenses,
            excluded_countries=excluded,
            session=http,
            country_shapes=country_shapes,
        )
        print(f"[geoBoundaries Permissive] Stats: {gb_stats}")

    # 4. Optional OSM Overpass API (ODbL-1.0)
    if use_osm:
        backfill_from_osm_overpass(
            point_records,
            by_wof_id,
            batch_size=args.batch_size,
            excluded_countries=excluded,
        )
    else:
        print(
            "[SKIP] OSM Overpass backfill is disabled (ODbL-1.0 switch is off; "
            "pass --enable-osm or set compliance.source_switches.osm=true to enable)."
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps({"by_wof_id": by_wof_id, "by_country": by_country}, ensure_ascii=False),
        encoding="utf-8",
    )
    print(f"Saved supplemental boundaries: by_wof_id={len(by_wof_id)}, by_country={len(by_country)} -> {args.output}")


if __name__ == "__main__":
    main()
