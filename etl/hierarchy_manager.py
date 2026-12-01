#!/usr/bin/env python3
"""
TerraBound Generic Administrative Hierarchy Builder:
Builds normalized multi-tier administrative hierarchy trees from custom GeoJSON layers
using config-driven field mappings, hierarchy strategies (code_prefix, parent_field,
spatial_join), and pluggable country adapters.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Optional

from shapely.geometry import shape
from shapely.strtree import STRtree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from adapters import OverlayAdapter, get_adapter
from downloader import atomic_json

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def _extract_names(props: dict, fields: dict, adapter: OverlayAdapter, level: str) -> tuple[str, dict]:
    name_field = fields.get("name", "name")
    primary_lang = fields.get("name_lang", "local")
    raw_name = str(props.get(name_field, "")).strip()

    zh_field = fields.get("name_zh")
    en_field = fields.get("name_en")
    local_field = fields.get("name_local")

    zh_val = str(props.get(zh_field, "")).strip() if zh_field else ""
    en_val = str(props.get(en_field, "")).strip() if en_field else ""
    local_val = str(props.get(local_field, "")).strip() if local_field else ""

    if primary_lang == "zh" and not zh_val:
        zh_val = raw_name
    elif primary_lang == "en" and not en_val:
        en_val = raw_name
    elif not local_val:
        local_val = raw_name

    if not local_val:
        local_val = raw_name or en_val or zh_val
    if not en_val:
        en_val = adapter.fallback_english_name(zh_val or local_val, level) or local_val or zh_val
    if not zh_val:
        zh_val = local_val or en_val

    name_obj = {"zh": zh_val, "en": en_val}
    if local_val:
        name_obj["local"] = local_val
    return raw_name or local_val, name_obj


def _load_layer_items(
    path: Path, level: str, fields: dict, adapter: OverlayAdapter, need_geom: bool
) -> list[dict]:
    if not path.is_file():
        raise FileNotFoundError(f"Required {level} layer missing: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    declared = data.get("crs", {}).get("properties", {}).get("name", "EPSG:4326")
    if declared not in (
        "EPSG:4326",
        "urn:ogc:def:crs:OGC:1.3:CRS84",
        "EPSG:4490",
        "urn:ogc:def:crs:EPSG::4490",
    ):
        raise ValueError(f"Normalize source CRS to WGS84 before building hierarchy: {declared}")

    code_field = fields.get("code", "code")
    items = []
    for feat in data.get("features", []):
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if adapter.should_skip_feature(props, geom):
            continue
        raw_code = str(props.get(code_field, "")).strip()
        if not raw_code:
            continue
        code = adapter.normalize_code(raw_code, level)
        raw_name, name_obj = _extract_names(props, fields, adapter, level)
        if not raw_name:
            continue
        item = {
            "code": code,
            "name": name_obj,
            "props": props,
            "geom": shape(geom) if need_geom and geom else None,
        }
        items.append(item)
    return items


def _spatial_parent_lookup(
    child_geom, parent_tree: Optional[STRtree], parent_geoms: list, parent_codes: list[str]
) -> Optional[str]:
    if child_geom is None or parent_tree is None:
        return None
    pt = child_geom.representative_point()
    for idx in parent_tree.query(pt):
        if parent_geoms[idx].covers(pt):
            return parent_codes[idx]
    best_code, best_area = None, 0.0
    for idx in parent_tree.query(child_geom):
        area = parent_geoms[idx].intersection(child_geom).area
        if area > best_area:
            best_area = area
            best_code = parent_codes[idx]
    return best_code


def _inline_parent_name(props: dict, fields: dict, level: str, fallback_code: str, adapter: OverlayAdapter) -> dict:
    name_key = fields.get(f"{level}_name")
    zh_key = fields.get(f"{level}_name_zh")
    en_key = fields.get(f"{level}_name_en")
    raw = str(props.get(name_key, "")).strip() if name_key else ""
    zh = str(props.get(zh_key, "")).strip() if zh_key else ""
    en = str(props.get(en_key, "")).strip() if en_key else ""
    lang = fields.get("name_lang", "local")
    if lang == "zh" and not zh:
        zh = raw
    elif lang == "en" and not en:
        en = raw
    local = raw or en or zh or fallback_code
    if not en:
        en = adapter.fallback_english_name(zh or local, level) or local
    if not zh:
        zh = local or en
    return {"zh": zh, "en": en, "local": local}


def resolve_available_layers(
    root: Path,
    overlay_cfg: dict,
    adapter: Optional[OverlayAdapter] = None,
    allow_partial: Optional[bool] = None,
    warn: bool = True,
) -> dict[str, Path]:
    layers_cfg = overlay_cfg.get("layers", {})
    configured: dict[str, str] = {}
    if layers_cfg.get("province"):
        configured["province"] = layers_cfg["province"]
    if layers_cfg.get("city"):
        configured["city"] = layers_cfg["city"]
    dist_rel = layers_cfg.get("district") or layers_cfg.get("county")
    if dist_rel:
        configured["district"] = dist_rel
    town_rel = (
        layers_cfg.get("township")
        or layers_cfg.get("subdistrict")
        or layers_cfg.get("adm4")
    )
    if town_rel:
        configured["township"] = town_rel

    if not configured:
        raise ValueError(
            f"Overlay {overlay_cfg.get('id')} has no configured layers (expected at least one of province/city/district/township)"
        )

    available: dict[str, Path] = {}
    missing: list[tuple[str, Path]] = []
    for level, rel in configured.items():
        full = root / rel
        if full.is_file():
            available[level] = full
        else:
            missing.append((level, full))

    if not available:
        first_level, first_path = missing[0]
        raise FileNotFoundError(
            f"[{overlay_cfg.get('id')}] Required {first_level} layer missing: {first_path}. "
            f"Please download/provide the overlay GeoJSON files before building."
        )

    effective_allow_partial = (
        bool(overlay_cfg.get("allow_partial_layers", False))
        if allow_partial is None
        else bool(allow_partial)
    )
    if missing:
        resolved_adapter = adapter or get_adapter(
            overlay_cfg.get("adapter"), overlay_cfg.get("country_code")
        )
        impacts = resolved_adapter.describe_partial_layer_impacts(
            set(available.keys()), {lvl for lvl, _ in missing}
        )
        missing_lines = "\n".join(f"  - {lvl}: {p}" for lvl, p in missing)
        impact_lines = "\n".join(f"  * {line}" for line in impacts) or "  * Reduced administrative hierarchy completeness."
        if not effective_allow_partial or overlay_cfg.get("strict_layers", False):
            raise FileNotFoundError(
                f"[{overlay_cfg.get('id')}] Incomplete overlay data — missing {len(missing)} configured layer file(s):\n"
                f"{missing_lines}\n"
                f"Please supply the missing file(s) for full hierarchy fidelity, OR pass --allow-partial-layers "
                f"(or set \"allow_partial_layers\": true in config) to force continuation with available layers {list(available.keys())}.\n"
                f"Impact if forced:\n{impact_lines}"
            )
        if warn:
            print(
                f"[{overlay_cfg.get('id')}] WARNING: Forcing partial-layer build (--allow-partial-layers) with {list(available.keys())}.\n"
                f"Missing layer file(s):\n{missing_lines}\n"
                f"Impact on output dataset:\n{impact_lines}",
                file=sys.stderr,
            )
    return available


def build_overlay_hierarchy(
    base_dir: Path | str,
    overlay_cfg: dict,
    write_output: bool = True,
    allow_partial: Optional[bool] = None,
    warn: bool = True,
) -> dict:
    root = Path(base_dir)
    adapter = get_adapter(overlay_cfg.get("adapter"), overlay_cfg.get("country_code"))
    available = resolve_available_layers(
        root, overlay_cfg, adapter=adapter, allow_partial=allow_partial, warn=warn
    )
    fields = overlay_cfg.get("fields", {})
    strategy = overlay_cfg.get("hierarchy_strategy", {"type": "code_prefix"})
    strategy_type = strategy.get("type", "code_prefix")
    need_geom = strategy_type == "spatial_join"
    has_prov_layer = "province" in available
    has_city_layer = "city" in available
    has_dist_layer = "district" in available

    provinces: dict[str, dict] = {}
    prov_geoms, prov_codes = [], []
    if has_prov_layer:
        for item in _load_layer_items(
            available["province"], "province", fields, adapter, need_geom
        ):
            provinces[item["code"]] = {
                "code": item["code"],
                "name": item["name"],
                "level": 1,
            }
            if need_geom and item["geom"] is not None:
                prov_geoms.append(item["geom"])
                prov_codes.append(item["code"])
    else:
        provinces = dict(adapter.builtin_provinces())
    prov_tree = STRtree(prov_geoms) if prov_geoms else None

    def _ensure_inline_parent(store: dict, code: Optional[str], level: str, props: dict, extra: dict) -> Optional[str]:
        if not code:
            return None
        if code in store:
            return code
        # Synthesize parent entry when parent layer file was omitted/missing and inline name/code fields exist
        has_inline_name = any(
            fields.get(k) and str(props.get(fields[k], "")).strip()
            for k in (f"{level}_name", f"{level}_name_zh", f"{level}_name_en")
        )
        if has_inline_name:
            entry = {
                "code": code,
                "name": _inline_parent_name(props, fields, level, code, adapter),
                **extra,
            }
            store[code] = entry
            return code
        return None

    cities: dict[str, dict] = {}
    city_geoms, city_codes = [], []
    if has_city_layer:
        for item in _load_layer_items(
            available["city"], "city", fields, adapter, need_geom
        ):
            code = item["code"]
            if strategy_type == "parent_field":
                pf = fields.get("province_code")
                prov_code = adapter.normalize_code(item["props"][pf], "province") if pf and item["props"].get(pf) else None
            elif strategy_type == "spatial_join":
                prov_code = _spatial_parent_lookup(item["geom"], prov_tree, prov_geoms, prov_codes)
            else:
                prov_code, _ = adapter.infer_parents(code, item["props"], "city", strategy)
            if prov_code and prov_code not in provinces:
                if not has_prov_layer:
                    prov_code = _ensure_inline_parent(provinces, prov_code, "province", item["props"], {"level": 1})
                else:
                    prov_code = None
            cities[code] = {
                "code": code,
                "name": item["name"],
                "parent_province": prov_code,
                "level": 1.5,
            }
            if need_geom and item["geom"] is not None:
                city_geoms.append(item["geom"])
                city_codes.append(code)
    city_tree = STRtree(city_geoms) if city_geoms else None

    district_path = available.get("district")
    township_path = available.get("township")

    districts: dict[str, dict] = {}
    dist_geoms, dist_codes = [], []
    if district_path:
        for item in _load_layer_items(
            district_path, "district", fields, adapter, bool(need_geom and township_path) or need_geom
        ):
            code = item["code"]
            if strategy_type == "parent_field":
                pf = fields.get("province_code")
                cf = fields.get("city_code")
                prov_code = adapter.normalize_code(item["props"][pf], "province") if pf and item["props"].get(pf) else None
                city_code = adapter.normalize_code(item["props"][cf], "city") if cf and item["props"].get(cf) else None
            elif strategy_type == "spatial_join":
                city_code = _spatial_parent_lookup(item["geom"], city_tree, city_geoms, city_codes)
                prov_code = cities[city_code]["parent_province"] if city_code else None
                if not prov_code:
                    prov_code = _spatial_parent_lookup(item["geom"], prov_tree, prov_geoms, prov_codes)
            else:
                prov_code, city_code = adapter.infer_parents(code, item["props"], "district", strategy)

            if prov_code and prov_code not in provinces:
                if has_prov_layer:
                    raise ValueError(f"Missing province {prov_code} for {code}")
                prov_code = _ensure_inline_parent(provinces, prov_code, "province", item["props"], {"level": 1})
            elif has_prov_layer and provinces and not prov_code:
                raise ValueError(f"Missing province {prov_code} for {code}")

            if city_code and city_code not in cities:
                if not has_city_layer:
                    city_code = _ensure_inline_parent(
                        cities, city_code, "city", item["props"], {"parent_province": prov_code, "level": 1.5}
                    )
                else:
                    city_code = None

            districts[code] = {
                "code": code,
                "name": item["name"],
                "parent_city": city_code,
                "parent_province": prov_code,
                "level": 2,
            }
            if need_geom and item["geom"] is not None:
                dist_geoms.append(item["geom"])
                dist_codes.append(code)
    dist_tree = STRtree(dist_geoms) if dist_geoms else None

    townships: dict[str, dict] = {}
    if township_path:
        for item in _load_layer_items(township_path, "township", fields, adapter, need_geom):
            code = item["code"]
            if strategy_type == "parent_field":
                df = fields.get("district_code") or fields.get("county_code")
                cf = fields.get("city_code")
                pf = fields.get("province_code")
                dist_code = adapter.normalize_code(item["props"][df], "district") if df and item["props"].get(df) else None
                city_code = adapter.normalize_code(item["props"][cf], "city") if cf and item["props"].get(cf) else None
                prov_code = adapter.normalize_code(item["props"][pf], "province") if pf and item["props"].get(pf) else None
            elif strategy_type == "spatial_join":
                dist_code = _spatial_parent_lookup(item["geom"], dist_tree, dist_geoms, dist_codes)
                city_code = districts[dist_code]["parent_city"] if dist_code and dist_code in districts else None
                prov_code = districts[dist_code]["parent_province"] if dist_code and dist_code in districts else None
                if not city_code:
                    city_code = _spatial_parent_lookup(item["geom"], city_tree, city_geoms, city_codes)
                if not prov_code and city_code and city_code in cities:
                    prov_code = cities[city_code]["parent_province"]
                if not prov_code:
                    prov_code = _spatial_parent_lookup(item["geom"], prov_tree, prov_geoms, prov_codes)
            else:
                prov_code, city_code, dist_code = adapter.infer_township_parents(
                    code, item["props"], strategy
                )

            if prov_code and prov_code not in provinces:
                if has_prov_layer:
                    raise ValueError(f"Missing province {prov_code} for township {code}")
                prov_code = _ensure_inline_parent(provinces, prov_code, "province", item["props"], {"level": 1})
            if city_code and city_code not in cities:
                if not has_city_layer:
                    city_code = _ensure_inline_parent(
                        cities, city_code, "city", item["props"], {"parent_province": prov_code, "level": 1.5}
                    )
                else:
                    city_code = None
            if dist_code and dist_code not in districts:
                if has_dist_layer:
                    raise ValueError(f"Missing district {dist_code} for township {code}")
                dist_code = _ensure_inline_parent(
                    districts,
                    dist_code,
                    "district",
                    item["props"],
                    {"parent_city": city_code, "parent_province": prov_code, "level": 2},
                )
            if dist_code and dist_code in districts:
                city_code = city_code or districts[dist_code].get("parent_city")
                prov_code = prov_code or districts[dist_code].get("parent_province")

            townships[code] = {
                "code": code,
                "name": item["name"],
                "parent_district": dist_code,
                "parent_city": city_code,
                "parent_province": prov_code,
                "level": 4,
            }

    hierarchy_db = {
        "metadata": {
            "overlay_id": overlay_cfg.get("id"),
            "country_code": overlay_cfg["country_code"],
            "country_name": overlay_cfg.get("country_name", {"zh": overlay_cfg["country_code"], "en": overlay_cfg["country_code"]}),
            "code_scheme": overlay_cfg.get("code_scheme", "local"),
            "adapter": adapter.name,
            "strategy": strategy_type,
            "provinces_count": len(provinces),
            "cities_count": len(cities),
            "districts_count": len(districts),
            "townships_count": len(townships),
        },
        "provinces": provinces,
        "cities": cities,
        "districts": districts,
        "townships": townships,
    }

    if write_output and overlay_cfg.get("hierarchy_output"):
        out_path = root / overlay_cfg["hierarchy_output"]
        atomic_json(str(out_path), hierarchy_db)
        print(
            f"[{overlay_cfg.get('id')}] Hierarchy generated: "
            f"{len(provinces)} provinces, {len(cities)} cities, "
            f"{len(districts)} districts, {len(townships)} townships -> {out_path}"
        )
    return hierarchy_db


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--overlay-id", help="Build only the matching custom_overlays[].id")
    parser.add_argument(
        "--allow-partial-layers",
        action="store_true",
        help="Force building hierarchy with available layers when some configured layer files are missing",
    )
    args = parser.parse_args()

    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    overlays = [o for o in cfg.get("custom_overlays", []) if o.get("enabled", True)]
    if args.overlay_id:
        overlays = [o for o in overlays if o.get("id") == args.overlay_id]
    if not overlays:
        raise ValueError("No matching enabled custom_overlays found in config")
    for overlay in overlays:
        build_overlay_hierarchy(
            args.root,
            overlay,
            write_output=True,
            allow_partial=True if args.allow_partial_layers else None,
        )


if __name__ == "__main__":
    main()
