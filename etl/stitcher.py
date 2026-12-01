#!/usr/bin/env python3
"""Strict Schema 1 ETL. Source omissions and geometry loss are never implicit."""
import argparse
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tarfile
import tempfile
from shapely.geometry import shape
from shapely.ops import unary_union
from shapely.strtree import STRtree
from shapely.validation import explain_validity
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from adapters import get_adapter
from geojson_stream import features as geojson_features
from hierarchy_manager import build_overlay_hierarchy, resolve_available_layers

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.json")
DEFAULT_I18N_CONFIG_PATH = Path(__file__).resolve().parents[1] / "i18n" / "config.json"
_WOF_LANG_TAGS_CACHE: dict[str, list[str]] | None = None


def load_wof_lang_tags(i18n_config_path: Path | None = None) -> dict[str, list[str]]:
    global _WOF_LANG_TAGS_CACHE
    if i18n_config_path is None and _WOF_LANG_TAGS_CACHE is not None:
        return _WOF_LANG_TAGS_CACHE
    path = Path(i18n_config_path) if i18n_config_path else DEFAULT_I18N_CONFIG_PATH
    cfg = json.loads(path.read_text(encoding="utf-8"))
    tags: dict[str, list[str]] = {}
    for item in cfg.get("languages", []):
        if isinstance(item, dict) and item.get("code"):
            code = item["code"]
            tags[code] = item.get("wof_tags") or [f"name:{code}_x_preferred"]
    if i18n_config_path is None:
        _WOF_LANG_TAGS_CACHE = tags
    return tags


def extract_direct_names(props: dict, lang_tags: dict[str, list[str]] | None = None) -> dict:
    lang_tags = lang_tags or load_wof_lang_tags()
    names = {}
    for lang, tags in lang_tags.items():
        val = None
        for tag in tags:
            v = props.get(tag)
            if v and isinstance(v, list) and len(v) > 0 and v[0]:
                val = str(v[0]).strip()
                break
            elif v and isinstance(v, str) and v.strip():
                val = v.strip()
                break
        if val:
            names[lang] = val
    local_name = str(props.get("wof:name") or props.get("name") or "").strip()
    if local_name:
        names["local"] = local_name
    return names


def load_config(path):
    with open(path, encoding="utf-8") as source:
        return json.load(source)


def resolve_etl_osm_enabled(cfg: dict, cli_override: bool | None = None) -> bool:
    if cli_override is not None:
        return bool(cli_override)
    switches = (cfg.get("compliance") or {}).get("source_switches") or {}
    return bool(switches.get("osm", False))


def filter_supplemental_boundaries(supp_data: dict, allow_osm: bool = False) -> tuple[dict, dict, int]:
    """Filter `supplemental_boundaries.json` according to the OSM/ODbL source switch."""
    raw_wof = (supp_data or {}).get("by_wof_id") or {}
    raw_cc = (supp_data or {}).get("by_country") or {}
    if allow_osm:
        return dict(raw_wof), dict(raw_cc), 0

    def _is_osm_or_odbl(entry: object) -> bool:
        if not isinstance(entry, dict):
            return False
        src = str(entry.get("source") or "").strip().lower()
        lic = str(entry.get("license") or "").strip().lower()
        return src.startswith("osm:") or "odbl" in lic

    skipped = 0
    kept_wof = {}
    for k, v in raw_wof.items():
        if _is_osm_or_odbl(v):
            skipped += 1
        else:
            kept_wof[k] = v
    kept_cc = {}
    for k, v in raw_cc.items():
        if _is_osm_or_odbl(v):
            skipped += 1
        else:
            kept_cc[k] = v
    return kept_cc and kept_wof or kept_wof, kept_cc, skipped

def unit(code, name, stable_id, scheme, local_type=None):
    obj = {"code": str(code), "name": name, "stable_id": stable_id, "code_scheme": scheme}
    if local_type:
        obj["local_type"] = str(local_type)
    return obj

def check_geometry(geometry):
    if not geometry or geometry.get("type") not in ("Polygon","MultiPolygon"):
        raise ValueError("Expected polygon geometry")
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    if not polygons:
        raise ValueError("Empty geometry")
    for polygon in polygons:
        if not polygon:
            raise ValueError("Empty polygon")
        for ring in polygon:
            if len(ring) < 4 or ring[0] != ring[-1] or len({tuple(p) for p in ring}) < 3:
                raise ValueError("Unclosed or degenerate ring")
            for point in ring:
                if len(point) != 2 or not all(math.isfinite(x) for x in point) or abs(point[0]) > 180 or abs(point[1]) > 90:
                    raise ValueError("Coordinate outside finite WGS84 range")
            if any(abs(a[0]-b[0]) > 180 for a,b in zip(ring,ring[1:])):
                raise ValueError("Unsplit antimeridian geometry unsupported")
    value = shape(geometry)
    if value.is_empty or value.area <= 0 or not value.is_valid:
        raise ValueError(explain_validity(value))

def quantize_geometry(geometry, decimals=None):
    if decimals is None:
        check_geometry(geometry)
        return geometry
    if not 0 <= decimals <= 15:
        raise ValueError("quantize decimals must be in 0..15")
    check_geometry(geometry)
    def quantize_polygon(polygon):
        return [[[round(x,decimals),round(y,decimals)] for x,y in ring] for ring in polygon]
    coordinates = geometry["coordinates"]
    result = {"type":geometry["type"],"coordinates":quantize_polygon(coordinates) if geometry["type"]=="Polygon"
              else [quantize_polygon(polygon) for polygon in coordinates]}
    # Fail the layer instead of promoting a surviving hole or reverting one adjacent face.
    check_geometry(result)
    return result

def source_records(path):
    path = Path(path)
    if path.suffix == ".db":
        connection = sqlite3.connect(path.resolve().as_uri()+"?mode=ro", uri=True)
        try:
            columns = {r[1] for r in connection.execute("PRAGMA table_info(geojson)")}
            if not {"id","body"} <= columns:
                raise ValueError("SQLite source requires geojson(id, body)")
            clause = " WHERE is_alt=0" if "is_alt" in columns else ""
            for (body,) in connection.execute("SELECT body FROM geojson"+clause+" ORDER BY id"):
                yield json.loads(body)
        finally:
            connection.close()
    elif str(path).endswith((".tar",".tar.bz2",".tar.gz",".tgz")):
        with tarfile.open(path,"r:*") as archive:
            for member in archive:
                if member.isfile() and member.name.endswith(".geojson") and "-alt-" not in member.name:
                    with archive.extractfile(member) as source:
                        yield json.load(source)
    else:
        raise ValueError("Supported WOF input: .db, .tar, .tar.bz2, .tar.gz, .tgz; extract .db.bz2 first")

def wof_active(props):
    return props.get("edtf:deprecated","uuuu") == "uuuu" and props.get("edtf:cessation","uuuu") == "uuuu" and props.get("mz:is_current",1) != 0

def _sanitize_ring_coords(ring, unwrap_antimeridian=False):
    cleaned = []
    for pt in ring:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            continue
        x, y = float(pt[0]), float(pt[1])
        if not (math.isfinite(x) and math.isfinite(y)):
            continue
        x = max(-180.0, min(180.0, x))
        y = max(-90.0, min(90.0, y))
        if unwrap_antimeridian and cleaned:
            prev_x = cleaned[-1][0]
            while x - prev_x > 180.0:
                x -= 360.0
            while prev_x - x > 180.0:
                x += 360.0
        cleaned.append([x, y])
    if len(cleaned) >= 3 and cleaned[0] != cleaned[-1]:
        cleaned.append(list(cleaned[0]))
    return cleaned


def _split_antimeridian_geom(geom):
    from shapely.affinity import translate
    from shapely.geometry import box
    from shapely.ops import unary_union

    parts = []
    for shift, clip_box in (
        (0.0, box(-180.0, -90.0, 180.0, 90.0)),
        (-360.0, box(180.0, -90.0, 540.0, 90.0)),
        (360.0, box(-540.0, -90.0, -180.0, 90.0)),
    ):
        clipped = geom.intersection(clip_box)
        if not clipped.is_empty and clipped.area > 0:
            if shift != 0.0:
                clipped = translate(clipped, xoff=shift)
            parts.append(clipped)
    if not parts:
        return geom
    return unary_union(parts)


def residual_geometry(geometry, covered, min_area=2e-6, min_compactness=0.08):
    """Return `geometry` minus `covered` (shapely), dropping slivers; None when nothing meaningful remains.

    Slivers come from boundary mismatches between sources: thin strips with a low isoperimetric
    ratio (4*pi*A/P^2) or a negligible area (default 2e-6 deg^2, roughly 0.025 km^2 at the equator).
    """
    from shapely.geometry import MultiPolygon, mapping
    from shapely.validation import make_valid

    base = shape(geometry)
    if not base.is_valid:
        base = make_valid(base)
    diff = base.difference(covered) if covered is not None and not covered.is_empty else base
    parts = []
    stack = [diff]
    while stack:
        g = stack.pop()
        if g.is_empty:
            continue
        if g.geom_type == "Polygon":
            if g.area >= min_area and g.length > 0 and 4 * math.pi * g.area / (g.length ** 2) >= min_compactness:
                parts.append(g)
        elif hasattr(g, "geoms"):
            stack.extend(g.geoms)
    if not parts:
        return None
    out = mapping(parts[0] if len(parts) == 1 else MultiPolygon(parts))
    try:
        check_geometry(out)
        return out
    except ValueError:
        return _repair_polygon_geometry(out)


def _repair_polygon_geometry(geometry):
    from shapely.geometry import mapping
    from shapely.ops import unary_union
    from shapely.validation import make_valid

    gtype = geometry.get("type")
    coords = geometry.get("coordinates")
    if gtype not in ("Polygon", "MultiPolygon") or not coords:
        return None

    def _clean_poly(poly, unwrap=False):
        rings = [_sanitize_ring_coords(r, unwrap_antimeridian=unwrap) for r in poly]
        return [r for r in rings if len(r) >= 4]

    needs_unwrap = False
    polys = [coords] if gtype == "Polygon" else coords
    for poly in polys:
        for ring in poly:
            if any(abs(a[0] - b[0]) > 180 for a, b in zip(ring, ring[1:])):
                needs_unwrap = True
                break

    if gtype == "Polygon":
        cleaned_coords = _clean_poly(coords, unwrap=needs_unwrap)
        if not cleaned_coords:
            return None
        sanitized = {"type": "Polygon", "coordinates": cleaned_coords}
    else:
        cleaned_polys = [_clean_poly(p, unwrap=needs_unwrap) for p in coords]
        cleaned_polys = [p for p in cleaned_polys if p]
        if not cleaned_polys:
            return None
        sanitized = {"type": "MultiPolygon", "coordinates": cleaned_polys}

    geom = make_valid(shape(sanitized))
    if needs_unwrap and not geom.is_empty:
        geom = _split_antimeridian_geom(geom)
    if geom.geom_type == "GeometryCollection":
        polys = [g for g in geom.geoms if g.geom_type in ("Polygon", "MultiPolygon") and g.area > 0]
        if not polys:
            return None
        geom = unary_union(polys)
    if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty or geom.area <= 0:
        return None
    if not geom.is_valid:
        geom = geom.buffer(0)
    if geom.geom_type not in ("Polygon", "MultiPolygon") or geom.is_empty or geom.area <= 0 or not geom.is_valid:
        return None
    return mapping(geom)


def _wof_county_to_feature(record, parents, countries_by_iso, decimals=None, repair=False):
    props = record.get("properties", {})
    country = str(props.get("iso:country", "")).upper().strip()
    if len(country) != 2 or not country.isascii() or not country.isalpha():
        if repair:
            return None
        raise ValueError("Missing or invalid source country")
    entity_id = str(props["wof:id"])
    hierarchies = props.get("wof:hierarchy", [])
    unique = {json.dumps(h, sort_keys=True) for h in hierarchies}
    if len(unique) > 1 and not repair:
        raise ValueError(f"Multiple hierarchies require an explicit policy: {entity_id}")
    hierarchy = hierarchies[0] if hierarchies else {}

    def parent(kind, default_local_type):
        parent_id = hierarchy.get(kind + "_id")
        if parent_id is None or parent_id == -1:
            return None
        metadata = parents.get(str(parent_id))
        if not metadata or metadata.get("wof:placetype") != kind or str(metadata.get("iso:country", "")).upper() != country:
            if repair:
                return None
            raise ValueError(f"Missing or wrong-country {kind} parent {parent_id} for {entity_id}")
        names = extract_direct_names(metadata)
        local_name = names.get("local") or metadata.get("wof:name") or "Unknown"
        en_name = names.get("en") or local_name
        zh_name = names.get("zh") or en_name
        ltype = metadata.get("wof:placetype_alt") or default_local_type
        if isinstance(ltype, list):
            ltype = ltype[0] if ltype else default_local_type
        result = unit(parent_id, {"zh": zh_name, "en": en_name, "local": metadata["wof:name"]}, f"wof_{parent_id}", "wof", local_type=ltype)
        result["names"] = names
        p_conc = metadata.get("wof:concordances", {})
        result["concordances"] = {"wd": p_conc.get("wd:id"), "gn": p_conc.get("gn:id")}
        return result

    geom = record["geometry"]
    try:
        quantized = quantize_geometry(geom, decimals)
    except ValueError:
        if not repair:
            raise
        repaired = _repair_polygon_geometry(geom)
        if repaired is None:
            return None
        try:
            quantized = quantize_geometry(repaired, decimals)
        except ValueError:
            return None

    names = extract_direct_names(props)
    local_name = names.get("local") or props.get("wof:name") or "Unknown"
    en_name = names.get("en") or local_name
    zh_name = names.get("zh") or en_name
    stable_id = f"wof_{entity_id}"
    c_info = countries_by_iso.get(country)
    if isinstance(c_info, dict) and "name" in c_info:
        adm0_unit = unit(country, c_info["name"], f"COUNTRY_{country}", "iso3166-1", local_type="Country")
        if c_info.get("names"):
            adm0_unit["names"] = c_info["names"]
        if c_info.get("concordances"):
            adm0_unit["concordances"] = c_info["concordances"]
    else:
        adm0_unit = unit(country, c_info or {"zh": country, "en": country}, f"COUNTRY_{country}", "iso3166-1", local_type="Country")
    ltype = props.get("wof:placetype_alt") or "County"
    if isinstance(ltype, list):
        ltype = ltype[0] if ltype else "County"
    properties = {
        "schema_version": 1,
        "stable_id": stable_id,
        "source_id": f"wof:{entity_id}",
        "adm0": adm0_unit,
        "adm1": parent("region", "Region"),
        "adm2": parent("macrocounty", "Macrocounty"),
        "adm3": unit(entity_id, {"zh": zh_name, "en": en_name, "local": props["wof:name"]}, stable_id, "wof", local_type=ltype),
        "adm4": None,
        "names": names,
        "concordances": {
            "wd": props.get("wof:concordances", {}).get("wd:id"),
            "gn": props.get("wof:concordances", {}).get("gn:id"),
        },
    }
    return {"type": "Feature", "properties": properties, "geometry": quantized}


def stream_wof_tar_archive(path, excluded_countries, decimals=None):
    # First pass stores actual parent metadata only; never reuses the county's name.
    parents = {}
    countries_by_iso = {}
    for record in source_records(path):
        props = record.get("properties", {})
        if props.get("wof:placetype") in ("region", "country", "macrocounty") and wof_active(props):
            parent_id = str(props["wof:id"])
            if parent_id in parents and parents[parent_id] != props:
                raise ValueError(f"Conflicting parent {parent_id}")
            parents[parent_id] = props
            if props.get("wof:placetype") == "country":
                iso = str(props.get("iso:country", "")).upper().strip()
                if len(iso) == 2:
                    c_names = extract_direct_names(props)
                    c_en = c_names.get("en") or c_names.get("local") or iso
                    c_zh = c_names.get("zh") or c_en
                    c_conc = props.get("wof:concordances") or {}
                    countries_by_iso[iso] = {
                        "name": {"zh": c_zh, "en": c_en},
                        "names": c_names,
                        "concordances": {"wd": c_conc.get("wd:id"), "gn": c_conc.get("gn:id")},
                    }
    for record in source_records(path):
        props = record.get("properties", {})
        if props.get("wof:placetype") != "county" or not wof_active(props):
            continue
        if (record.get("geometry") or {}).get("type") not in ("Polygon", "MultiPolygon"):
            continue
        country = str(props.get("iso:country", "")).upper().strip()
        if country in excluded_countries:
            continue
        yield _wof_county_to_feature(record, parents, countries_by_iso, decimals)

_WOF_PLACETYPE_TO_LEVEL = {
    "country": "country",
    "region": "province",
    "macrocounty": "city",
    "county": "district",
}


class WofEnrichmentIndex:
    """Indexes WOF multilingual names and concordances for excluded countries to enrich custom overlays."""

    def __init__(self) -> None:
        self.by_code: dict[tuple[str, str, str], dict] = {}
        self.by_name: dict[tuple[str, str, str], dict] = {}
        self._spatial: dict[tuple[str, str], list[tuple[object, dict]]] = {}
        self._trees: dict[tuple[str, str], tuple[STRtree, list[tuple[object, dict]]]] = {}

    @staticmethod
    def _default_norm(name: str) -> str:
        return " ".join(str(name).strip().lower().split())

    def add_wof_record(self, record: dict, adapter=None) -> None:
        props = record.get("properties") or {}
        if not wof_active(props):
            return
        placetype = props.get("wof:placetype")
        level = _WOF_PLACETYPE_TO_LEVEL.get(placetype)
        if not level:
            return
        levels = ("district", "city") if placetype == "county" else (level,)
        country = str(props.get("iso:country", "")).upper().strip()
        if not country:
            return

        names = extract_direct_names(props)
        raw_conc = props.get("wof:concordances") or {}
        concordances = {
            "wd": raw_conc.get("wd:id"),
            "gn": raw_conc.get("gn:id"),
        }
        payload = {
            "wof_id": str(props.get("wof:id") or "").strip(),
            "wof_name": str(props.get("wof:name") or "").strip(),
            "names": names,
            "concordances": concordances,
        }

        # Index by all external codes (e.g. gb:id, iso:id, fips:code, hasc:id, wof:id)
        for key, val in raw_conc.items():
            if val is None:
                continue
            raw_val = str(val).strip()
            if not raw_val:
                continue
            for idx_level in levels:
                norm_code = adapter.normalize_code(raw_val, idx_level) if adapter else raw_val
                self.by_code[(country, idx_level, raw_val)] = payload
                self.by_code[(country, idx_level, norm_code)] = payload

        # Index by normalized names across extracted languages + wof:name
        candidates = set(names.values())
        if props.get("wof:name"):
            candidates.add(str(props["wof:name"]))
        for cand in candidates:
            for idx_level in levels:
                norm = adapter.normalize_match_name(cand, idx_level) if adapter else self._default_norm(cand)
                if norm:
                    self.by_name.setdefault((country, idx_level, norm), payload)

        # Index geometry for spatial fallback
        geom_dict = record.get("geometry")
        if geom_dict and geom_dict.get("type") in ("Polygon", "MultiPolygon"):
            try:
                geom = shape(geom_dict)
                if not geom.is_empty:
                    self._spatial.setdefault((country, level), []).append((geom, payload))
            except Exception:
                pass

    def _get_tree(self, country: str, level: str):
        key = (country, level)
        if key not in self._trees:
            items = self._spatial.get(key, [])
            if items:
                self._trees[key] = (STRtree([g for g, _ in items]), items)
            else:
                self._trees[key] = (None, [])
        return self._trees[key]

    def lookup(
        self,
        country: str,
        level: str,
        code: str | None = None,
        names_to_try: list[str] | None = None,
        geom=None,
        adapter=None,
    ) -> dict | None:
        country = country.upper().strip()
        if code:
            hit = self.by_code.get((country, level, str(code).strip()))
            if hit:
                return hit
        for name in names_to_try or []:
            norm = adapter.normalize_match_name(name, level) if adapter else self._default_norm(name)
            if norm:
                hit = self.by_name.get((country, level, norm))
                if hit:
                    return hit
        if geom is not None:
            tree, items = self._get_tree(country, level)
            if tree is not None:
                pt = geom.representative_point()
                for idx in tree.query(pt):
                    g, payload = items[idx]
                    if g.covers(pt):
                        return payload
                best_payload, best_area = None, 0.0
                for idx in tree.query(geom):
                    g, payload = items[idx]
                    area = g.intersection(geom).area
                    if area > best_area:
                        best_area = area
                        best_payload = payload
                if best_payload is not None:
                    return best_payload
        return None


def build_wof_enrichment_index(
    path, excluded_countries: set[str], adapters_by_country: dict | None = None
) -> WofEnrichmentIndex:
    index = WofEnrichmentIndex()
    if not excluded_countries:
        return index
    adapters_by_country = adapters_by_country or {}
    for record in source_records(path):
        props = record.get("properties") or {}
        country = str(props.get("iso:country", "")).upper().strip()
        if country in excluded_countries:
            index.add_wof_record(record, adapters_by_country.get(country))
    return index


def _merge_enrichment(unit_obj: dict, enriched: dict | None) -> dict:
    if not enriched:
        return unit_obj
    enriched_names = enriched.get("names") or {}
    merged_names = dict(enriched_names)
    local_name = unit_obj["name"].get("local")
    # Fill missing zh/en (or placeholder identical to local) from WOF enrichment
    if enriched_names.get("en") and (not unit_obj["name"].get("en") or unit_obj["name"]["en"] == local_name):
        unit_obj["name"]["en"] = enriched_names["en"]
    zh_cand = enriched_names.get("zh") or enriched_names.get("zh-hans")
    if zh_cand and (not unit_obj["name"].get("zh") or unit_obj["name"]["zh"] == local_name):
        unit_obj["name"]["zh"] = zh_cand
    for k in ("zh", "en", "local"):
        if unit_obj["name"].get(k) and k not in merged_names:
            merged_names[k] = unit_obj["name"][k]
    unit_obj["names"] = merged_names
    unit_obj["concordances"] = {
        k: v for k, v in (enriched.get("concordances") or {}).items() if v is not None
    }
    return unit_obj


def load_overlay_features(
    base_dir,
    overlay_cfg: dict,
    enrichment: WofEnrichmentIndex | None = None,
    decimals=None,
    allow_partial: bool | None = None,
) -> list[dict]:
    root = Path(base_dir)
    country_code = overlay_cfg["country_code"].upper().strip()
    adapter = get_adapter(overlay_cfg.get("adapter"), country_code)
    country_name = overlay_cfg.get("country_name", {"zh": country_code, "en": country_code})
    code_scheme = overlay_cfg.get("code_scheme", "local")
    source_prefix = overlay_cfg.get("source_prefix", overlay_cfg.get("id", "custom"))
    stable_prefix = overlay_cfg.get("stable_id_prefix", f"{country_code}_")
    fields = overlay_cfg.get("fields", {})
    available = resolve_available_layers(
        root, overlay_cfg, adapter=adapter, allow_partial=allow_partial, warn=True
    )
    province_path = available.get("province")
    city_path = available.get("city")
    district_path = available.get("district")
    township_path = available.get("township")

    hierarchy_rel = overlay_cfg.get("hierarchy_output")
    if hierarchy_rel and (root / hierarchy_rel).is_file():
        hierarchy = json.loads((root / hierarchy_rel).read_text(encoding="utf-8"))
        # Rebuild dynamically if cached hierarchy lacks a newly added layer or still references a removed layer
        if (
            (township_path is not None and not hierarchy.get("townships"))
            or (district_path is not None and not (hierarchy.get("districts") or hierarchy.get("counties")))
            or (city_path is None and hierarchy.get("cities"))
            or (not hierarchy.get("provinces") and adapter.builtin_provinces())
        ):
            hierarchy = build_overlay_hierarchy(
                root, overlay_cfg, write_output=False, allow_partial=allow_partial, warn=False
            )
    else:
        hierarchy = build_overlay_hierarchy(
            root, overlay_cfg, write_output=False, allow_partial=allow_partial, warn=False
        )

    provinces = hierarchy.get("provinces", {})
    cities = hierarchy.get("cities", {})
    districts = hierarchy.get("districts") or hierarchy.get("counties") or {}
    townships = hierarchy.get("townships") or {}
    covered_districts = {
        t["parent_district"]
        for t in townships.values()
        if t.get("parent_district")
    }

    def _validate_crs(fc_data: dict) -> None:
        declared = fc_data.get("crs", {}).get("properties", {}).get("name", "EPSG:4326")
        if declared not in (
            "EPSG:4326",
            "urn:ogc:def:crs:OGC:1.3:CRS84",
            "EPSG:4490",
            "urn:ogc:def:crs:EPSG::4490",
        ):
            raise ValueError(f"Normalize source CRS explicitly before stitching: {declared}")

    code_field = fields.get("code", "code")
    township_scheme = overlay_cfg.get("township_code_scheme") or adapter.default_township_scheme(code_scheme)
    unit_cache = {}
    output = []

    def _country_unit() -> dict:
        c_sid = f"COUNTRY_{country_code}"
        if c_sid not in unit_cache:
            cu = unit(country_code, dict(country_name), c_sid, "iso3166-1")
            if enrichment is not None:
                _merge_enrichment(
                    cu,
                    enrichment.lookup(
                        country_code,
                        "country",
                        code=country_code,
                        names_to_try=[country_name.get("zh", ""), country_name.get("en", "")],
                        adapter=adapter,
                    ),
                )
            cu.setdefault("local_type", "Country")
            unit_cache[c_sid] = cu
        return unit_cache[c_sid]

    def _wof_spatial_province(geom_dict: dict | None) -> dict | None:
        if enrichment is None or not geom_dict:
            return None
        hit = enrichment.lookup(country_code, "province", geom=shape(geom_dict), adapter=adapter)
        if not hit or not hit.get("wof_id"):
            return None
        wid = hit["wof_id"]
        p_sid = f"wof_{wid}"
        if p_sid not in unit_cache:
            names = hit.get("names") or {}
            loc = names.get("local") or hit.get("wof_name") or wid
            en = names.get("en") or loc
            zh = names.get("zh") or names.get("zh-hans") or en
            pu = unit(wid, {"zh": zh, "en": en, "local": loc}, p_sid, "wof", local_type="Region")
            _merge_enrichment(pu, hit)
            unit_cache[p_sid] = pu
        return unit_cache[p_sid]

    def _province_unit(province_code: str | None, geom_dict: dict | None = None) -> dict | None:
        if not province_code or province_code not in provinces:
            return _wof_spatial_province(geom_dict)
        p_sid = f"{stable_prefix}{province_code}"
        if p_sid not in unit_cache:
            pu = unit(province_code, dict(provinces[province_code]["name"]), p_sid, code_scheme)
            if enrichment is not None:
                _merge_enrichment(
                    pu,
                    enrichment.lookup(
                        country_code,
                        "province",
                        code=province_code,
                        names_to_try=[pu["name"].get("zh", ""), pu["name"].get("en", ""), pu["name"].get("local", "")],
                        adapter=adapter,
                    ),
                )
            pu.setdefault("local_type", "Province")
            unit_cache[p_sid] = pu
        return unit_cache[p_sid]

    def _city_unit(city_code: str | None) -> dict | None:
        if not city_code or city_code not in cities:
            return None
        ci_sid = f"{stable_prefix}{city_code}"
        if ci_sid not in unit_cache:
            ciu = unit(city_code, dict(cities[city_code]["name"]), ci_sid, code_scheme)
            if enrichment is not None:
                _merge_enrichment(
                    ciu,
                    enrichment.lookup(
                        country_code,
                        "city",
                        code=city_code,
                        names_to_try=[ciu["name"].get("zh", ""), ciu["name"].get("en", ""), ciu["name"].get("local", "")],
                        adapter=adapter,
                    ),
                )
            ciu.setdefault("local_type", "Prefecture-level city")
            unit_cache[ci_sid] = ciu
        return unit_cache[ci_sid]

    def _district_unit(dist_code: str | None, geom_dict: dict | None = None) -> dict | None:
        if not dist_code or dist_code not in districts:
            return None
        d_sid = f"{stable_prefix}{dist_code}"
        if d_sid not in unit_cache:
            du = unit(dist_code, dict(districts[dist_code]["name"]), d_sid, code_scheme)
            if enrichment is not None:
                dist_shape = shape(geom_dict) if (geom_dict and not cities) else None
                _merge_enrichment(
                    du,
                    enrichment.lookup(
                        country_code,
                        "district",
                        code=dist_code,
                        names_to_try=[du["name"].get("zh", ""), du["name"].get("en", ""), du["name"].get("local", "")],
                        geom=dist_shape,
                        adapter=adapter,
                    ),
                )
            du.setdefault("local_type", "District/County")
            unit_cache[d_sid] = du
        return unit_cache[d_sid]

    if district_path is not None:
        data = json.loads(district_path.read_text(encoding="utf-8"))
        _validate_crs(data)
        for record in data.get("features", []):
            props = record.get("properties") or {}
            geom_dict = record.get("geometry") or {}
            if adapter.should_skip_feature(props, geom_dict):
                continue
            code = adapter.normalize_code(str(props.get(code_field, "")).strip(), "district")
            if code in covered_districts:
                # Partitioned by child ADM4 townships; avoid overlapping parent+child polygons.
                continue
            metadata = districts.get(code)
            if not metadata:
                raise ValueError(f"District has no verified hierarchy entry: {code}")

            province_code = metadata.get("parent_province")
            if province_path is not None and provinces and province_code not in provinces:
                raise ValueError(f"Dangling province {province_code}")
            city_code = metadata.get("parent_city")
            if city_code and city_code not in cities:
                city_code = None
            if city_code and province_code and cities[city_code].get("parent_province") and cities[city_code].get("parent_province") != province_code:
                raise ValueError(f"Wrong province for city {city_code}")

            country_unit = _country_unit()
            province_unit = _province_unit(province_code, geom_dict)
            city_unit = _city_unit(city_code)
            district_unit = _district_unit(code, geom_dict)
            assert district_unit is not None

            properties = {
                "schema_version": 1,
                "stable_id": f"{stable_prefix}{code}",
                "source_id": f"{source_prefix}:{code}",
                "adm0": country_unit,
                "adm1": province_unit,
                "adm2": city_unit,
                "adm3": district_unit,
                "adm4": None,
            }
            if district_unit.get("names"):
                properties["names"] = district_unit["names"]
            if district_unit.get("concordances"):
                properties["concordances"] = district_unit["concordances"]
            try:
                validated_geom = quantize_geometry(geom_dict, decimals)
            except ValueError as err:
                raise ValueError(
                    f"Invalid geometry for entity '{properties['stable_id']}' "
                    f"(source_id='{properties['source_id']}'): {err}; "
                    "repair polygon topology in GIS or exclude this record before import"
                ) from err
            output.append(
                {"type": "Feature", "properties": properties, "geometry": validated_geom}
            )

    if township_path is not None:
        t_data = json.loads(township_path.read_text(encoding="utf-8"))
        _validate_crs(t_data)
        for record in t_data.get("features", []):
            props = record.get("properties") or {}
            geom_dict = record.get("geometry") or {}
            if adapter.should_skip_feature(props, geom_dict):
                continue
            code = adapter.normalize_code(str(props.get(code_field, "")).strip(), "township")
            metadata = townships.get(code)
            if not metadata:
                raise ValueError(f"Township has no verified hierarchy entry: {code}")

            province_code = metadata.get("parent_province")
            if province_path is not None and provinces and province_code not in provinces:
                raise ValueError(f"Dangling province {province_code} for township {code}")
            city_code = metadata.get("parent_city")
            if city_code and city_code not in cities:
                city_code = None
            dist_code = metadata.get("parent_district")
            if district_path is not None and dist_code and districts and dist_code not in districts:
                raise ValueError(f"Dangling district {dist_code} for township {code}")

            country_unit = _country_unit()
            province_unit = _province_unit(province_code, geom_dict)
            city_unit = _city_unit(city_code)
            district_unit = _district_unit(dist_code)

            t_sid = f"{stable_prefix}{code}"
            if t_sid in unit_cache:
                township_unit = unit_cache[t_sid]
            else:
                township_unit = unit(code, dict(metadata["name"]), t_sid, township_scheme)
                township_unit.setdefault("local_type", "Township/Subdistrict")
                unit_cache[t_sid] = township_unit

            properties = {
                "schema_version": 1,
                "stable_id": t_sid,
                "source_id": f"{source_prefix}:{code}",
                "adm0": country_unit,
                "adm1": province_unit,
                "adm2": city_unit,
                "adm3": district_unit,
                "adm4": township_unit,
            }
            try:
                validated_geom = quantize_geometry(geom_dict, decimals)
            except ValueError as err:
                raise ValueError(
                    f"Invalid geometry for entity '{properties['stable_id']}' "
                    f"(source_id='{properties['source_id']}'): {err}; "
                    "repair polygon topology in GIS or exclude this record before import"
                ) from err
            output.append(
                {"type": "Feature", "properties": properties, "geometry": validated_geom}
            )

    if district_path is None and township_path is None:
        # Graceful degradation when user downloaded only city (ADM2) and/or province (ADM1) layers
        covered_provinces: set[str] = set()
        if city_path is not None:
            c_data = json.loads(city_path.read_text(encoding="utf-8"))
            _validate_crs(c_data)
            for record in c_data.get("features", []):
                props = record.get("properties") or {}
                geom_dict = record.get("geometry") or {}
                if adapter.should_skip_feature(props, geom_dict):
                    continue
                code = adapter.normalize_code(str(props.get(code_field, "")).strip(), "city")
                metadata = cities.get(code)
                if not metadata:
                    raise ValueError(f"City has no verified hierarchy entry: {code}")
                province_code = metadata.get("parent_province")
                if province_code:
                    covered_provinces.add(province_code)
                country_unit = _country_unit()
                if adapter.is_province_level_city(code, province_code, props):
                    province_unit = _province_unit(province_code, geom_dict)
                    if province_unit is None:
                        p_sid = f"{stable_prefix}{code}"
                        province_unit = unit_cache.setdefault(
                            p_sid,
                            unit(code, dict(metadata["name"]), p_sid, code_scheme, local_type="Province"),
                        )
                    leaf_sid = province_unit["stable_id"]
                    adm2_unit = None
                    leaf_unit = province_unit
                else:
                    province_unit = _province_unit(province_code, geom_dict)
                    adm2_unit = _city_unit(code)
                    assert adm2_unit is not None
                    leaf_sid = adm2_unit["stable_id"]
                    leaf_unit = adm2_unit
                properties = {
                    "schema_version": 1,
                    "stable_id": leaf_sid,
                    "source_id": f"{source_prefix}:{code}",
                    "adm0": country_unit,
                    "adm1": province_unit,
                    "adm2": adm2_unit,
                    "adm3": None,
                    "adm4": None,
                }
                if leaf_unit.get("names"):
                    properties["names"] = leaf_unit["names"]
                if leaf_unit.get("concordances"):
                    properties["concordances"] = leaf_unit["concordances"]
                validated_geom = quantize_geometry(geom_dict, decimals)
                output.append({"type": "Feature", "properties": properties, "geometry": validated_geom})

        if province_path is not None and (city_path is None or len(covered_provinces) < len(provinces)):
            p_data = json.loads(province_path.read_text(encoding="utf-8"))
            _validate_crs(p_data)
            for record in p_data.get("features", []):
                props = record.get("properties") or {}
                geom_dict = record.get("geometry") or {}
                if adapter.should_skip_feature(props, geom_dict):
                    continue
                code = adapter.normalize_code(str(props.get(code_field, "")).strip(), "province")
                if city_path is not None and code in covered_provinces:
                    continue
                country_unit = _country_unit()
                province_unit = _province_unit(code)
                assert province_unit is not None
                properties = {
                    "schema_version": 1,
                    "stable_id": province_unit["stable_id"],
                    "source_id": f"{source_prefix}:{code}",
                    "adm0": country_unit,
                    "adm1": province_unit,
                    "adm2": None,
                    "adm3": None,
                    "adm4": None,
                }
                if province_unit.get("names"):
                    properties["names"] = province_unit["names"]
                if province_unit.get("concordances"):
                    properties["concordances"] = province_unit["concordances"]
                validated_geom = quantize_geometry(geom_dict, decimals)
                output.append({"type": "Feature", "properties": properties, "geometry": validated_geom})

    if not output:
        raise ValueError(f"Custom overlay {overlay_cfg.get('id')} has no administrative faces")
    return output


def build_auto_policy_mask(base_dir: Path, config: dict, allow_partial: bool | None = None):
    from shapely.geometry import MultiPolygon as ShapelyMultiPolygon
    from shapely.ops import unary_union

    polys = []
    for overlay in config.get("custom_overlays", []):
        if not overlay.get("enabled", True):
            continue
        adapter = get_adapter(overlay.get("adapter"), overlay.get("country_code"))
        available = resolve_available_layers(
            base_dir, overlay, adapter=adapter, allow_partial=allow_partial, warn=False
        )
        layer_path = (
            available.get("province")
            or available.get("city")
            or available.get("district")
            or available.get("township")
        )
        if layer_path is None:
            continue
        fc = json.loads(layer_path.read_text(encoding="utf-8"))
        declared = fc.get("crs", {}).get("properties", {}).get("name", "EPSG:4326")
        if declared not in (
            "EPSG:4326",
            "urn:ogc:def:crs:OGC:1.3:CRS84",
            "EPSG:4490",
            "urn:ogc:def:crs:EPSG::4490",
        ):
            raise ValueError(f"Overlay CRS needs explicit WGS84 normalization: {declared}")
        for feat in fc.get("features", []):
            props = feat.get("properties") or {}
            geom_dict = feat.get("geometry") or {}
            if adapter.should_skip_feature(props, geom_dict):
                continue
            polys.extend(_extract_valid_polygons(shape(geom_dict)))
    if not polys:
        raise ValueError("Cannot build --policy-mask auto: no valid polygons found in enabled custom_overlays")
    merged = unary_union(polys)
    valid_parts = _extract_valid_polygons(merged)
    if not valid_parts:
        raise ValueError("Auto policy mask collapsed to empty geometry")
    return valid_parts[0] if len(valid_parts) == 1 else ShapelyMultiPolygon(valid_parts)


def load_custom_overlays(
    base_dir,
    config: dict,
    enrichment: WofEnrichmentIndex | None = None,
    decimals=None,
    allow_partial: bool | None = None,
) -> list[dict]:
    features = []
    for overlay in config.get("custom_overlays", []):
        if overlay.get("enabled", True):
            features.extend(
                load_overlay_features(
                    base_dir, overlay, enrichment, decimals, allow_partial=allow_partial
                )
            )
    return features

def write_stitched(output_path, records):
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True,exist_ok=True)
    staged = None
    identities, countries = set(), set()
    try:
        with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=output_path.parent,delete=False) as out:
            staged = out.name
            out.write('{"type":"FeatureCollection","features":[')
            for record in records:
                properties = record["properties"]
                identity = properties["stable_id"]
                try:
                    check_geometry(record["geometry"])
                except ValueError as err:
                    raise ValueError(
                        f"Invalid geometry for entity '{identity}' "
                        f"(source_id='{properties.get('source_id', '')}'): {err}; "
                        "repair polygon topology or exclude this record"
                    ) from err
                if identity in identities:
                    raise ValueError(f"Duplicate identity {identity}")
                if identities:
                    out.write(",")
                # One Feature per line also allows bounded streaming i18n ingestion.
                out.write("\n"+json.dumps(record,ensure_ascii=False,allow_nan=False))
                identities.add(identity)
                countries.add(properties["adm0"]["code"])
            if not identities:
                raise ValueError("No administrative faces")
            out.write('],"metadata":'+json.dumps({"schema_version":1,"feature_count":len(identities),
                "countries_with_faces":sorted(countries),"coverage_claim":"individual faces only",
                "geometry_policy":"source and quantized validity; no unsplit antimeridian; no simplification"})+"}")
            out.flush()
            os.fsync(out.fileno())
        if sum(1 for _ in geojson_features(staged)) != len(identities):
            raise ValueError("Staged count mismatch")
        os.replace(staged,output_path)
        return len(identities)
    finally:
        if staged and os.path.exists(staged):
            os.unlink(staged)

def _extract_valid_polygons(geom) -> list:
    if geom.is_empty:
        return []
    if not geom.is_valid:
        geom = geom.buffer(0)
    if geom.is_empty:
        return []
    if geom.geom_type == "Polygon":
        return [geom] if geom.area > 0 and geom.is_valid else []
    if geom.geom_type in ("MultiPolygon", "GeometryCollection"):
        out = []
        for sub in geom.geoms:
            out.extend(_extract_valid_polygons(sub))
        return out
    return []


def exclude_policy_overlaps(records, mask, clip=False, min_clipped_ratio=0.0, min_sliver_area=0.0):
    if not (0.0 <= min_clipped_ratio <= 1.0):
        raise ValueError(f"min_clipped_ratio must be within 0.0..=1.0, got {min_clipped_ratio}")
    if min_sliver_area < 0.0:
        raise ValueError(f"min_sliver_area must be >= 0.0, got {min_sliver_area}")
    from shapely.geometry import MultiPolygon as ShapelyMultiPolygon, mapping
    from shapely.ops import unary_union
    for record in records:
        geom = shape(record["geometry"])
        orig_area = geom.area
        if geom.intersection(mask).area > 0:
            if not clip:
                raise ValueError(f"Overseas face overlaps policy coverage: {record['properties']['stable_id']}")
            orig_parts = list(geom.geoms) if geom.geom_type == "MultiPolygon" else [geom]
            kept_polys = []
            for orig_part in orig_parts:
                part_area = orig_part.area
                if part_area <= 0:
                    continue
                if orig_part.intersection(mask).area <= 0:
                    # Genuine pre-existing island/component that never touched mask: preserve intact.
                    kept_polys.append(orig_part)
                    continue
                diff = orig_part.difference(mask)
                pieces = _extract_valid_polygons(diff)
                for piece in pieces:
                    if min_sliver_area > 0.0 and piece.area < min_sliver_area:
                        continue
                    if min_clipped_ratio > 0.0 and (piece.area / part_area) < min_clipped_ratio:
                        continue
                    kept_polys.append(piece)
            if not kept_polys:
                continue
            clipped = kept_polys[0] if len(kept_polys) == 1 else unary_union(kept_polys)
            if clipped.geom_type not in ("Polygon", "MultiPolygon") or clipped.is_empty or clipped.area <= 0:
                polys = _extract_valid_polygons(clipped)
                if not polys:
                    continue
                clipped = polys[0] if len(polys) == 1 else ShapelyMultiPolygon(polys)
            if not clipped.is_valid:
                clipped = clipped.buffer(0)
                if clipped.geom_type not in ("Polygon", "MultiPolygon") or clipped.is_empty or clipped.area <= 0 or not clipped.is_valid:
                    continue
            if min_clipped_ratio > 0.0 and orig_area > 0 and (clipped.area / orig_area) < min_clipped_ratio:
                continue
            record = dict(record)
            record["geometry"] = mapping(clipped)
        yield record

def _wof_parent_to_feature(record, parents, countries_by_iso, placetype, decimals=None, repair=False):
    props = record.get("properties", {})
    country = str(props.get("iso:country", "")).upper().strip()
    if len(country) != 2 or not country.isascii() or not country.isalpha():
        return None
    entity_id = str(props["wof:id"])
    geom = record.get("geometry")
    if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
        return None
    try:
        quantized = quantize_geometry(geom, decimals)
    except ValueError:
        if not repair:
            raise
        repaired = _repair_polygon_geometry(geom)
        if repaired is None:
            return None
        try:
            quantized = quantize_geometry(repaired, decimals)
        except ValueError:
            return None

    names = extract_direct_names(props)
    local_name = names.get("local") or props.get("wof:name") or "Unknown"
    en_name = names.get("en") or local_name
    zh_name = names.get("zh") or en_name
    stable_id = f"COUNTRY_{country}" if placetype in ("country", "dependency") else f"wof_{entity_id}"

    c_info = countries_by_iso.get(country)
    adm0_ltype = "Dependency" if placetype == "dependency" else "Country"
    if isinstance(c_info, dict) and "name" in c_info:
        adm0_unit = unit(country, c_info["name"], f"COUNTRY_{country}", "iso3166-1", local_type=adm0_ltype)
        if c_info.get("names"):
            adm0_unit["names"] = c_info["names"]
        if c_info.get("concordances"):
            adm0_unit["concordances"] = c_info["concordances"]
    else:
        adm0_unit = unit(country, {"zh": zh_name, "en": en_name}, f"COUNTRY_{country}", "iso3166-1", local_type=adm0_ltype)

    adm1_unit = None
    adm2_unit = None
    if placetype == "region":
        adm1_unit = unit(entity_id, {"zh": zh_name, "en": en_name, "local": local_name}, stable_id, "wof", local_type="Region")
        adm1_unit["names"] = names
    elif placetype == "macrocounty":
        hier = (props.get("wof:hierarchy") or [{}])[0]
        reg_id = hier.get("region_id")
        if reg_id is not None and reg_id != -1 and str(reg_id) in parents:
            rm = parents[str(reg_id)]
            rn = extract_direct_names(rm)
            rl = rn.get("local") or rm.get("wof:name") or "Unknown"
            re_ = rn.get("en") or rl
            rz = rn.get("zh") or re_
            adm1_unit = unit(reg_id, {"zh": rz, "en": re_, "local": rm.get("wof:name")}, f"wof_{reg_id}", "wof", local_type="Region")
            adm1_unit["names"] = rn
        adm2_unit = unit(entity_id, {"zh": zh_name, "en": en_name, "local": local_name}, stable_id, "wof", local_type="Macrocounty")
        adm2_unit["names"] = names

    properties = {
        "schema_version": 1,
        "stable_id": stable_id,
        "source_id": f"wof:{entity_id}",
        "adm0": adm0_unit,
        "adm1": adm1_unit,
        "adm2": adm2_unit,
        "adm3": None,
        "adm4": None,
        "names": names,
        "concordances": {
            "wd": props.get("wof:concordances", {}).get("wd:id"),
            "gn": props.get("wof:concordances", {}).get("gn:id"),
        },
    }
    return {"type": "Feature", "properties": properties, "geometry": quantized}


def main():
    parser = argparse.ArgumentParser(description="Strict TerraBound Schema 1 ETL (Custom GeoJSON conversion & WOF stitching)")
    parser.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to ETL config.json")
    parser.add_argument("--root", help="Base directory for relative paths in config.json (defaults to repository root)")
    parser.add_argument("--wof-source", help="Optional .db or tar archive; downloaded .db.bz2 must be extracted first")
    parser.add_argument("--output", help="Output Schema 1 GeoJSON path")
    parser.add_argument("--policy-mask", help="Reviewed WGS84 policy coverage GeoJSON (required when compliance.mandatory_excluded_countries is non-empty)")
    parser.add_argument("--clip-policy-overlap", action="store_true", help="Clip overseas faces against --policy-mask instead of failing on border slivers")
    parser.add_argument(
        "--min-clipped-ratio",
        type=float,
        default=0.0,
        help="When --clip-policy-overlap is enabled, drop cut fragments/features whose remaining area / original area is below this ratio (0.0..1.0, e.g. 0.05)",
    )
    parser.add_argument(
        "--min-sliver-area",
        type=float,
        default=0.0,
        help="When --clip-policy-overlap is enabled, drop newly severed border-cut polygon crumbs smaller than this area in square degrees (e.g. 1e-5)",
    )
    parser.add_argument(
        "--allow-partial-layers",
        action="store_true",
        help="Force continuing when some configured overlay layer files are missing (prints hierarchy impact warning)",
    )
    parser.add_argument("--repair-wof", action="store_true", help="Repair or skip invalid/incomplete raw WOF county geometries and hierarchies")
    parser.add_argument("--supplemental-boundaries", help="Optional JSON from backfill_boundaries.py for Point-only WOF records and missing countries")
    parser.add_argument("--fallback-missing-counties", action="store_true", help="Emit macrocounty/region/country faces for countries without county polygons")
    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="osm_override", action="store_const", const=True, help="Allow ODbL-1.0 OSM entries from --supplemental-boundaries")
    osm_grp.add_argument("--disable-osm", dest="osm_override", action="store_const", const=False, help="Exclude ODbL-1.0 OSM entries from --supplemental-boundaries")
    parser.add_argument("--quantize", type=int, help="Disabled pending shared-boundary and metric error validation")
    args = parser.parse_args()
    if args.quantize is not None:
        raise ValueError("Layer quantization is disabled pending shared-boundary and error validation")
    cfg = load_config(args.config)
    root = Path(args.root).resolve() if args.root else Path(__file__).resolve().parents[1]
    enabled_overlays = [o for o in cfg.get("custom_overlays", []) if o.get("enabled", True)]
    destination = args.output or str(root / cfg.get("stitcher", {}).get("output_geojson_path", "data/stitched_global_l2.geojson"))
    allow_partial = True if args.allow_partial_layers else None

    if not args.wof_source:
        if not enabled_overlays:
            raise ValueError(
                "Nothing to import: supply --wof-source and/or enable at least one entry in custom_overlays in your config"
            )
        custom_features = load_custom_overlays(root, cfg, None, args.quantize, allow_partial=allow_partial)
        count = write_stitched(destination, custom_features)
        print(f"Validated and atomically wrote {count} faces to {destination}")
        return

    source = Path(args.wof_source).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    supp_by_wof_id = {}
    supp_by_country = {}
    allow_osm = resolve_etl_osm_enabled(cfg, getattr(args, "osm_override", None))
    supp_path = Path(args.supplemental_boundaries) if args.supplemental_boundaries else (root / "data/wof_raw/supplemental_boundaries.json")
    if supp_path.is_file():
        supp_data = json.loads(supp_path.read_text(encoding="utf-8"))
        supp_by_wof_id, supp_by_country, skipped_osm = filter_supplemental_boundaries(supp_data, allow_osm=allow_osm)
        if skipped_osm:
            print(
                f"[Compliance] Skipped {skipped_osm} ODbL/OSM supplemental boundary records "
                "(pass --enable-osm or set compliance.source_switches.osm=true to include)."
            )

    excluded = {c.upper() for c in cfg.get("compliance", {}).get("mandatory_excluded_countries", [])}
    overlay_countries = {
        o["country_code"].upper().strip() for o in enabled_overlays if o.get("country_code")
    }
    enrichment_countries = excluded | overlay_countries
    mask = None
    if args.policy_mask:
        if args.policy_mask.strip().lower() == "auto":
            mask = build_auto_policy_mask(root, cfg, allow_partial=allow_partial)
        else:
            with open(args.policy_mask, encoding="utf-8") as source_file:
                policy = json.load(source_file)
            declared = policy.get("crs", {}).get("properties", {}).get("name", "EPSG:4326")
            if declared not in (
                "EPSG:4326",
                "urn:ogc:def:crs:OGC:1.3:CRS84",
                "EPSG:4490",
                "urn:ogc:def:crs:EPSG::4490",
            ):
                raise ValueError(f"Policy mask needs explicit WGS84 normalization: {declared}")
            policy_geometry = policy.get("geometry", policy)
            check_geometry(policy_geometry)
            mask = shape(policy_geometry)
    elif excluded:
        raise ValueError(
            f"Config excludes {sorted(excluded)} via compliance.mandatory_excluded_countries; "
            "pass --policy-mask auto (or <reviewed-wgs84-mask.geojson>), or set mandatory_excluded_countries to [] "
            "in your config when converting WOF data without regional exclusions"
        )

    adapters_by_country = {
        o["country_code"].upper(): get_adapter(o.get("adapter"), o.get("country_code"))
        for o in enabled_overlays
        if o.get("country_code")
    }
    if str(source).endswith((".tar", ".tar.bz2", ".tar.gz", ".tgz")):
        enrichment = WofEnrichmentIndex()
        parents = {}
        countries_by_iso = {}
        counties_countries = set()
        supp_touched_countries: set[str] = set()
        staged_counties = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".ndjson")
        staged_counties_path = staged_counties.name
        staged_fallbacks = tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, suffix=".ndjson")
        staged_fallbacks_path = staged_fallbacks.name
        try:
            for record in source_records(source):
                props = record.get("properties") or {}
                if not wof_active(props):
                    continue
                placetype = props.get("wof:placetype")
                country = str(props.get("iso:country", "")).upper().strip()
                wid_str = str(props.get("wof:id") or "")
                if country in enrichment_countries and placetype in _WOF_PLACETYPE_TO_LEVEL:
                    enrichment.add_wof_record(record, adapter=adapters_by_country.get(country))
                gtype = (record.get("geometry") or {}).get("type")
                if gtype not in ("Polygon", "MultiPolygon") and wid_str in supp_by_wof_id:
                    supp_entry = supp_by_wof_id[wid_str]
                    record = dict(record)
                    record["geometry"] = supp_entry["geometry"]
                    gtype = record["geometry"].get("type")
                    supp_cc = str(supp_entry.get("iso_country") or "").upper().strip()
                    if not country and len(supp_cc) == 2:
                        # WOF leaves iso:country empty on some territory records; backfill infers it from coordinates.
                        props = dict(props, **{"iso:country": supp_cc})
                        record["properties"] = props
                        country = supp_cc
                    if country and country not in excluded:
                        supp_touched_countries.add(country)
                if placetype in ("region", "country", "macrocounty", "dependency"):
                    parent_id = str(props["wof:id"])
                    if parent_id in parents and parents[parent_id] != props:
                        raise ValueError(f"Conflicting parent {parent_id}")
                    parents[parent_id] = props
                    if placetype in ("country", "dependency") and len(country) == 2:
                        c_names = extract_direct_names(props)
                        c_en = c_names.get("en") or c_names.get("local") or country
                        c_zh = c_names.get("zh") or c_en
                        c_conc = props.get("wof:concordances") or {}
                        if country not in countries_by_iso or placetype == "country":
                            countries_by_iso[country] = {
                                "name": {"zh": c_zh, "en": c_en},
                                "names": c_names,
                                "concordances": {"wd": c_conc.get("wd:id"), "gn": c_conc.get("gn:id")},
                            }
                    if args.fallback_missing_counties and country not in excluded and len(country) == 2 and gtype in ("Polygon", "MultiPolygon"):
                        staged_fallbacks.write(json.dumps(record, ensure_ascii=False) + "\n")
                elif (
                    placetype == "county"
                    and country not in excluded
                    and gtype in ("Polygon", "MultiPolygon")
                ):
                    counties_countries.add(country)
                    staged_counties.write(json.dumps(record, ensure_ascii=False) + "\n")
            staged_counties.close()
            staged_fallbacks.close()

            def iter_staged_all():
                emitted_countries = set()
                seen_sids = set()
                # Countries touched by supplemental polygons are often only partly covered by counties
                # (WOF has no native county polygons there). Cascade the fallback through every coarser
                # level, emitting only what finer levels left uncovered, so partial backfill never opens holes.
                cascade_ccs = supp_touched_countries if args.fallback_missing_counties else set()
                covered_shapes: dict[str, list] = {}
                with open(staged_counties_path, encoding="utf-8") as f:
                    for line in f:
                        feat = _wof_county_to_feature(json.loads(line), parents, countries_by_iso, args.quantize, repair=args.repair_wof)
                        if feat is not None:
                            sid = feat["properties"]["stable_id"]
                            if sid in seen_sids:
                                continue
                            seen_sids.add(sid)
                            feat_cc = feat["properties"]["adm0"]["code"]
                            emitted_countries.add(feat_cc)
                            if feat_cc in cascade_ccs:
                                covered_shapes.setdefault(feat_cc, []).append(shape(feat["geometry"]))
                            yield feat
                if args.fallback_missing_counties:
                    by_cc_level: dict[tuple[str, str], list[dict]] = {}
                    with open(staged_fallbacks_path, encoding="utf-8") as f:
                        for line in f:
                            rec = json.loads(line)
                            p = rec.get("properties") or {}
                            cc = str(p.get("iso:country", "")).upper().strip()
                            pt = p.get("wof:placetype")
                            if (cc not in emitted_countries or cc in cascade_ccs) and pt in ("macrocounty", "region", "country", "dependency"):
                                by_cc_level.setdefault((cc, pt), []).append(rec)
                    all_fb_ccs = {cc for cc, _ in by_cc_level} | set(supp_by_country.keys())
                    for cc in sorted(all_fb_ccs):
                        if cc in excluded:
                            continue
                        cascade = cc in cascade_ccs
                        if cc in emitted_countries and not cascade:
                            continue
                        emitted_for_cc = cc in emitted_countries
                        covered = unary_union(covered_shapes[cc]) if covered_shapes.get(cc) else None
                        for lvl in ("macrocounty", "region", "country", "dependency"):
                            recs = by_cc_level.get((cc, lvl), [])
                            if not recs:
                                continue
                            level_shapes = []
                            for rec in recs:
                                feat = _wof_parent_to_feature(rec, parents, countries_by_iso, lvl, args.quantize, repair=args.repair_wof)
                                if feat is None:
                                    continue
                                if cascade and covered is not None:
                                    remainder = residual_geometry(feat["geometry"], covered)
                                    if remainder is None:
                                        continue
                                    feat["geometry"] = quantize_geometry(remainder, args.quantize)
                                sid = feat["properties"]["stable_id"]
                                if sid in seen_sids:
                                    alt_sid = f"wof_{rec['properties']['wof:id']}"
                                    if alt_sid in seen_sids:
                                        continue
                                    feat["properties"]["stable_id"] = alt_sid
                                    sid = alt_sid
                                seen_sids.add(sid)
                                emitted_for_cc = True
                                if cascade:
                                    level_shapes.append(shape(feat["geometry"]))
                                yield feat
                            if cascade:
                                if level_shapes:
                                    covered = unary_union(level_shapes + ([covered] if covered is not None else []))
                                continue
                            if emitted_for_cc:
                                break
                        if not emitted_for_cc and cc in supp_by_country:
                            sc = supp_by_country[cc]
                            nm = sc.get("name") or cc
                            sid = f"COUNTRY_{cc}"
                            if sid in seen_sids:
                                continue
                            seen_sids.add(sid)
                            cu = unit(cc, {"zh": nm, "en": nm}, sid, "iso3166-1", local_type="Country")
                            yield {
                                "type": "Feature",
                                "properties": {
                                    "schema_version": 1,
                                    "stable_id": sid,
                                    "source_id": sc.get("source", "natural_earth_10m"),
                                    "adm0": cu,
                                    "adm1": None,
                                    "adm2": None,
                                    "adm3": None,
                                    "adm4": None,
                                },
                                "geometry": quantize_geometry(sc["geometry"], args.quantize),
                            }

            custom_features = load_custom_overlays(root, cfg, enrichment, args.quantize, allow_partial=allow_partial)
            overseas = iter_staged_all()
            if mask is not None:
                overseas = exclude_policy_overlaps(
                    overseas,
                    mask,
                    clip=args.clip_policy_overlap,
                    min_clipped_ratio=args.min_clipped_ratio,
                    min_sliver_area=args.min_sliver_area,
                )
            count = write_stitched(destination, itertools.chain(custom_features, overseas))
        finally:
            if not staged_counties.closed:
                staged_counties.close()
            if os.path.exists(staged_counties_path):
                os.unlink(staged_counties_path)
            if not staged_fallbacks.closed:
                staged_fallbacks.close()
            if os.path.exists(staged_fallbacks_path):
                os.unlink(staged_fallbacks_path)
    else:
        enrichment = build_wof_enrichment_index(source, enrichment_countries, adapters_by_country)
        custom_features = load_custom_overlays(root, cfg, enrichment, args.quantize, allow_partial=allow_partial)
        overseas = stream_wof_tar_archive(source, excluded, args.quantize)
        if mask is not None:
            overseas = exclude_policy_overlaps(
                overseas,
                mask,
                clip=args.clip_policy_overlap,
                min_clipped_ratio=args.min_clipped_ratio,
                min_sliver_area=args.min_sliver_area,
            )
        count = write_stitched(destination, itertools.chain(custom_features, overseas))
    print(f"Validated and atomically wrote {count} faces to {destination}")

if __name__=="__main__":
    main()
