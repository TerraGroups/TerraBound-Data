#!/usr/bin/env python3
"""
China Village-Level Administrative Boundaries (ADM4 & ADM4+ADM5) ETL,
CRS De-Offsetting, Authoritative NBS Verification, FGB Builder, and Chinese i18n Pack Generator.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import gc
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.request

from shapely import to_geojson as shapely_to_geojson
from shapely.geometry import Point, Polygon, MultiPolygon, shape
from shapely.ops import unary_union
from shapely.strtree import STRtree
from shapely.validation import make_valid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from authority import ProvinceNbsAuthority, fallback_en_name, norm_zh_name
from crs_detector import (
    CrsDetectionReport,
    apply_transform_to_geom,
    detect_crs_offset,
)
from dbf_reader import DbfReadStats, iter_shp_records
from province_rules import PROVINCES, PROVINCES_BY_SLUG, ProvinceSpec, clean_code_str, pick_field


BASE_DIR = Path("/opt/terrabound-china")
BIN_BUILDER = BASE_DIR / "bin/terrabound-FGBbuilder"
BIN_CLI = BASE_DIR / "bin/terrabound-cli"
REF_DIR = BASE_DIR / "reference"
WORK_DIR = BASE_DIR / "work"
STATE_DIR = BASE_DIR / "state"
OUT_DIR = BASE_DIR / "output"
RELEASE_BASE_URL = "https://github.com/thedavidweng/china-village-boundaries/releases/download/v2026.06"

MIN_VALID_AREA = 1e-12
_RE_NON_ASCII = re.compile(r"[^A-Za-z0-9_.:-]")


def log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def check_host_resources() -> dict:
    """Read /proc/meminfo, /proc/loadavg, and disk usage; throttle briefly if high."""
    mem_total_kb = 1
    mem_avail_kb = 1
    with open("/proc/meminfo", "r", encoding="utf-8") as fh:
        for line in fh:
            if line.startswith("MemTotal:"):
                mem_total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_avail_kb = int(line.split()[1])
    mem_used_pct = 100.0 * (1.0 - mem_avail_kb / max(1, mem_total_kb))
    load_1m = float(open("/proc/loadavg", "r", encoding="utf-8").read().split()[0])
    disk = shutil.disk_usage(BASE_DIR)
    disk_used_pct = 100.0 * disk.used / max(1, disk.total)
    info = {
        "mem_used_pct": round(mem_used_pct, 1),
        "mem_avail_mb": round(mem_avail_kb / 1024.0, 1),
        "load_1m": load_1m,
        "disk_used_pct": round(disk_used_pct, 1),
        "disk_free_gb": round(disk.free / (1024 ** 3), 2),
    }
    if mem_used_pct > 78.0 or load_1m > 1.8:
        log(f"Resource guard pause (mem={info['mem_used_pct']}%, load={load_1m:.2f}): sleeping 3s + gc")
        gc.collect()
        time.sleep(3)
    return info


def sanitize_ascii_code(raw: str, fallback: str) -> str:
    s = _RE_NON_ASCII.sub("", str(raw or "").strip())
    return s if s else fallback


def repair_geometry(geom):
    """Repair Shapely geometry to strictly valid Polygon/MultiPolygon with disjoint parts."""
    if geom is None or geom.is_empty:
        return None
    try:
        if not geom.is_valid:
            geom = make_valid(geom)
    except Exception:
        try:
            geom = geom.buffer(0)
        except Exception:
            return None
    if geom.is_empty:
        return None

    polys: list[Polygon] = []
    stack = [geom]
    while stack:
        g = stack.pop()
        if g.is_empty:
            continue
        if g.geom_type == "Polygon":
            if g.area > MIN_VALID_AREA:
                if not g.is_valid:
                    g = g.buffer(0)
                if g.geom_type == "Polygon" and not g.is_empty and g.area > MIN_VALID_AREA:
                    polys.append(g)
                elif g.geom_type == "MultiPolygon":
                    stack.extend(g.geoms)
        elif hasattr(g, "geoms"):
            stack.extend(g.geoms)

    if not polys:
        return None
    if len(polys) == 1:
        merged = polys[0]
    else:
        # Fuse touching/overlapping parts so terrabound-core check_components_only succeeds
        merged = unary_union(polys)
        if not merged.is_valid:
            merged = make_valid(merged)
        if merged.geom_type == "GeometryCollection":
            sub = [g for g in merged.geoms if g.geom_type in ("Polygon", "MultiPolygon") and g.area > MIN_VALID_AREA]
            if not sub:
                return None
            merged = unary_union(sub)
        if merged.geom_type not in ("Polygon", "MultiPolygon") or merged.is_empty or merged.area <= MIN_VALID_AREA:
            return None

    # Validate coordinates are finite and within WGS84 bounds
    minx, miny, maxx, maxy = merged.bounds
    if not all(math.isfinite(v) for v in (minx, miny, maxx, maxy)):
        return None
    if minx < -180.0 or maxx > 180.0 or miny < -90.0 or maxy > 90.0:
        return None
    return merged


def load_tianditu_for_province(prov_code: str) -> tuple[object | None, dict[str, dict], dict[str, dict]]:
    """
    Load Tianditu province geom, cities dict, and counties dict filtered to `prov_code`.
    Returns (prov_geom, cities_by_code, counties_by_code).
    """
    prov_prefix = prov_code[:2]
    tianditu_dir = REF_DIR / "tianditu"

    prov_geom = None
    prov_file = tianditu_dir / "中国_省.geojson"
    if prov_file.is_file():
        data = json.loads(prov_file.read_text(encoding="utf-8"))
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            gb = clean_code_str(props.get("gb", ""))
            if gb.startswith("156") and len(gb) == 9:
                gb = gb[3:]
            if gb[:2] == prov_prefix:
                g = repair_geometry(shape(feat["geometry"]))
                if g is not None:
                    prov_geom = g if prov_geom is None else unary_union([prov_geom, g])

    cities: dict[str, dict] = {}
    city_file = tianditu_dir / "中国_市.geojson"
    if city_file.is_file():
        data = json.loads(city_file.read_text(encoding="utf-8"))
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            gb = clean_code_str(props.get("gb", ""))
            if gb.startswith("156") and len(gb) == 9:
                gb = gb[3:]
            if gb[:2] == prov_prefix and len(gb) == 6:
                g = repair_geometry(shape(feat["geometry"]))
                name = str(props.get("name") or "").strip()
                if g is not None and name and name != "境界线":
                    cities[gb] = {"code": gb, "name": name, "geom": g}

    counties: dict[str, dict] = {}
    county_file = tianditu_dir / "中国_县.geojson"
    if county_file.is_file():
        data = json.loads(county_file.read_text(encoding="utf-8"))
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            gb = clean_code_str(props.get("gb", ""))
            if gb.startswith("156") and len(gb) == 9:
                gb = gb[3:]
            if gb[:2] == prov_prefix and len(gb) == 6:
                g = repair_geometry(shape(feat["geometry"]))
                name = str(props.get("name") or "").strip()
                if g is not None and name and name != "境界线":
                    counties[gb] = {"code": gb, "name": name, "geom": g}

    return prov_geom, cities, counties


class SpatialLookup:
    """Fast STRtree spatial index for assigning parent polygons (county/township/coverage)."""

    def __init__(self, items: list[tuple[str, object, dict]]) -> None:
        self.items = items
        self.geoms = [g for _, g, _ in items]
        self.tree = STRtree(self.geoms) if self.geoms else None

    def find_container(self, geom) -> tuple[str, dict] | None:
        if self.tree is None or geom is None or geom.is_empty:
            return None
        pt = geom.representative_point()
        for idx in self.tree.query(pt):
            if self.geoms[idx].covers(pt):
                code, _, meta = self.items[idx]
                return code, meta
        best_idx = None
        best_area = 0.0
        for idx in self.tree.query(geom):
            try:
                area = self.geoms[idx].intersection(geom).area
            except Exception:
                continue
            if area > best_area:
                best_area = area
                best_idx = idx
        if best_idx is not None and best_area > 0.0:
            code, _, meta = self.items[best_idx]
            return code, meta
        return None

    def is_covered(self, geom, area_ratio_threshold: float = 0.5) -> bool:
        if self.tree is None or geom is None or geom.is_empty:
            return False
        pt = geom.representative_point()
        for idx in self.tree.query(pt):
            if self.geoms[idx].covers(pt):
                return True
        g_area = geom.area
        if g_area <= 0:
            return True
        covered_area = 0.0
        for idx in self.tree.query(geom):
            try:
                covered_area += self.geoms[idx].intersection(geom).area
            except Exception:
                continue
            if covered_area >= g_area * area_ratio_threshold:
                return True
        return False


def download_and_extract_province(prov: ProvinceSpec, manifest: dict) -> Path:
    """Download zip (with sha256 verification) and extract into WORK_DIR/<slug>."""
    asset = next((a for a in manifest["assets"] if a["file"] == prov.zip_file), None)
    if asset is None:
        raise ValueError(f"Asset {prov.zip_file} not found in manifest.json")
    prov_work = WORK_DIR / prov.slug
    if prov_work.exists():
        shutil.rmtree(prov_work)
    prov_work.mkdir(parents=True, exist_ok=True)
    zip_path = prov_work / prov.zip_file
    url = f"{RELEASE_BASE_URL}/{prov.zip_file}"
    log(f"[{prov.slug}] Downloading {prov.zip_file} ({asset['bytes'] / 1e6:.1f} MB)...")
    for attempt in range(1, 4):
        try:
            with urllib.request.urlopen(url, timeout=180) as resp, zip_path.open("wb") as out:
                shutil.copyfileobj(resp, out, length=1024 * 1024)
            break
        except Exception as err:
            if attempt == 3:
                raise
            log(f"[{prov.slug}] Download retry {attempt} after error: {err}")
            time.sleep(3 * attempt)

    h = hashlib.sha256()
    with zip_path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    digest = h.hexdigest()
    if digest != asset["sha256"]:
        raise ValueError(f"SHA256 mismatch for {prov.zip_file}: {digest} != {asset['sha256']}")

    extract_dir = prov_work / "extracted"
    extract_dir.mkdir()
    subprocess.run(
        ["unzip", "-q", "-o", str(zip_path), "-d", str(extract_dir)],
        check=True,
    )
    zip_path.unlink(missing_ok=True)
    return extract_dir


def find_shps(extract_dir: Path) -> list[Path]:
    return sorted(extract_dir.rglob("*.shp"))


def sample_for_crs_check(
    shp_path: Path, prov_code: str, max_sample: int = 3500
) -> tuple[dict[str, list], DbfReadStats]:
    """Read a fast sample of geometries grouped by 6-digit county code for CRS detection."""
    stats = DbfReadStats()
    by_county: dict[str, list] = defaultdict(list)
    total = 0
    for _, attrs, geom_dict, _ in iter_shp_records(shp_path, stats):
        if not geom_dict or geom_dict.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        try:
            g = shape(geom_dict)
        except Exception:
            continue
        if g.is_empty:
            continue
        ccode = clean_code_str(pick_field(attrs, "county_code"))
        if not ccode:
            vcode = clean_code_str(pick_field(attrs, "village_code"))
            if len(vcode) >= 6 and vcode[:6].isdigit():
                ccode = vcode[:6]
        if not ccode or not ccode.isdigit() or len(ccode) < 6:
            ccode = prov_code
        else:
            ccode = ccode[:6]
        by_county[ccode].append(g)
        total += 1
        if total >= max_sample:
            break
    return by_county, stats


def choose_best_version(
    candidates: list[Path],
    prov: ProvinceSpec,
    tianditu_counties: dict[str, object],
    tianditu_prov_geom,
) -> tuple[Path, CrsDetectionReport, list[dict]]:
    """Evaluate candidate shapefiles by CRS offset, encoding cleanliness, and attribute richness."""
    evaluations: list[dict] = []
    best_path = candidates[0]
    best_crs = None
    best_score = -1e9

    for shp in candidates:
        by_county, stats = sample_for_crs_check(shp, prov.code)
        crs_rep = detect_crs_offset(by_county, tianditu_counties, tianditu_prov_geom)
        # Rank candidates: prefer true WGS84 (or cleanly repairable GCJ-02), clean UTF-8 without U+FFFD
        med = min(crs_rep.median_errors_m.values()) if crs_rep.median_errors_m else 9999.0
        score = 0.0
        if crs_rep.status == "WGS84_VERIFIED":
            score += 100.0
        elif crs_rep.status in ("PSEUDO_WGS84_GCJ02", "PSEUDO_WGS84_BD09"):
            score += 60.0
        elif crs_rep.status == "PROJECTED_NON_WGS84":
            score -= 1000.0
        score -= med * 0.05
        score -= stats.replacement_char_records * 0.5
        if "修正" in shp.name or "新" in shp.name or "WGS84" in shp.name:
            score += 10.0
        if "纠偏" in shp.name and stats.replacement_char_records > 0:
            score -= 50.0
        evaluations.append({
            "file": shp.name,
            "crs_status": crs_rep.status,
            "transform": crs_rep.recommended_transform,
            "median_errors_m": crs_rep.median_errors_m,
            "replacement_char_records_sample": stats.replacement_char_records,
            "score": round(score, 2),
        })
        if score > best_score:
            best_score = score
            best_path = shp
            best_crs = crs_rep

    assert best_crs is not None
    return best_path, best_crs, evaluations


def make_unit(
    stable_id: str,
    code: str,
    code_scheme: str,
    zh_name: str,
    en_name: str | None = None,
    local_type: str | None = None,
) -> dict:
    zh = str(zh_name or "").strip() or code
    en = str(en_name or "").strip() or fallback_en_name(zh, code)
    obj = {
        "stable_id": stable_id,
        "code_scheme": code_scheme,
        "code": code,
        "name": {"zh": zh, "en": en, "local": zh},
    }
    if local_type:
        obj["local_type"] = local_type
    return obj


class CanonicalUnitRegistry:
    """
    Guarantees that every AdminUnit sharing a `stable_id` has 100% identical fields,
    required by `terrabound-core::validate_record_metadata`.
    """

    def __init__(self) -> None:
        self.units: dict[str, dict] = {}

    def intern(
        self,
        stable_id: str,
        code: str,
        code_scheme: str,
        zh_name: str,
        en_name: str | None = None,
        local_type: str | None = None,
    ) -> dict:
        if stable_id in self.units:
            return self.units[stable_id]
        u = make_unit(stable_id, code, code_scheme, zh_name, en_name, local_type)
        self.units[stable_id] = u
        return u


def _make_unique_sid(base_sid: str, used: set[str]) -> str:
    if base_sid not in used:
        used.add(base_sid)
        return base_sid
    idx = 2
    while f"{base_sid}__dup{idx}" in used:
        idx += 1
    sid = f"{base_sid}__dup{idx}"
    used.add(sid)
    return sid


def infer_admin_hierarchy_for_record(
    prov: ProvinceSpec,
    attrs: dict,
    geom,
    nbs: ProvinceNbsAuthority,
    county_spatial: SpatialLookup,
    city_spatial: SpatialLookup,
    township_spatial: SpatialLookup | None,
    raw_level_hint: int,  # 4 or 5
    zhejiang_fallback_codes: dict[int, str] | None = None,
    row_idx: int = 0,
    tianditu_county_keys: set[str] | None = None,
) -> tuple[int, str, str, str, str, str, str, str, str, str, dict]:
    """
    Extract & reconcile full hierarchy (city, county, township, village) + verify against authority.
    Returns:
      (level, city_code, city_name, county_code, county_name,
       town_code, town_name, vill_code, vill_name, verify_status, verify_detail)
    """
    p_code = prov.code
    raw_city_code = clean_code_str(pick_field(attrs, "city_code"))
    raw_city_name = pick_field(attrs, "city_name")
    raw_county_code = clean_code_str(pick_field(attrs, "county_code"))
    raw_county_name = pick_field(attrs, "county_name")
    raw_town_code = clean_code_str(pick_field(attrs, "township_code"))
    raw_town_name = pick_field(attrs, "township_name")
    raw_vill_code = clean_code_str(pick_field(attrs, "village_code"))
    raw_vill_name = pick_field(attrs, "village_name")

    if not raw_vill_code and zhejiang_fallback_codes and row_idx in zhejiang_fallback_codes:
        raw_vill_code = zhejiang_fallback_codes[row_idx]

    # Strip "156" ISO numeric prefix if present
    for val in (raw_vill_code, raw_town_code, raw_county_code):
        pass
    if raw_vill_code.startswith("156") and len(raw_vill_code) in (9, 12, 15):
        raw_vill_code = raw_vill_code[3:]
    if raw_town_code.startswith("156") and len(raw_town_code) in (12, 15):
        raw_town_code = raw_town_code[3:]
    if raw_county_code.startswith("156") and len(raw_county_code) == 9:
        raw_county_code = raw_county_code[3:]

    # Determine actual level (4 vs 5)
    level = raw_level_hint
    if raw_vill_code.isdigit() and len(raw_vill_code) == 9 and not raw_town_code:
        level = 4
        raw_town_code = raw_vill_code
        raw_town_name = raw_town_name or raw_vill_name
    elif raw_vill_code.isdigit() and len(raw_vill_code) == 12 and raw_vill_code.endswith("000"):
        # 12-digit code ending in 000 is a township-level code in GB/T 10114
        if not raw_town_code or raw_town_code[:9] == raw_vill_code[:9]:
            level = 4
            raw_town_code = raw_vill_code[:9]
            raw_town_name = raw_town_name or raw_vill_name

    # Resolve county_code (6-digit) - validate against NBS/Tianditu so local 6-digit village codes (e.g. Shanghai 310501) aren't mistaken for counties
    county_code6 = ""
    valid_counties = set(tianditu_county_keys) if tianditu_county_keys is not None else set()
    for cand in (raw_county_code, raw_town_code, raw_vill_code):
        if cand.isdigit() and len(cand) >= 6 and cand[:2] == p_code[:2]:
            c6 = cand[:6]
            if (c6 in valid_counties) or (nbs.lookup_unit(c6) is not None) or (nbs.lookup_hist(c6) is not None):
                county_code6 = c6
                break
    if not county_code6:
        hit = county_spatial.find_container(geom)
        if hit:
            county_code6, cmeta = hit
            if not raw_county_name:
                raw_county_name = cmeta["name"]

    # Resolve township_code (9-digit)
    town_code9 = ""
    for tc_cand in (raw_town_code, raw_vill_code):
        if tc_cand.isdigit() and len(tc_cand) >= 9 and tc_cand[:2] == p_code[:2]:
            t9 = tc_cand[:9]
            if (nbs.lookup_unit(t9) is not None) or (nbs.lookup_hist(t9) is not None) or (not county_code6 or t9[:6] == county_code6):
                town_code9 = t9
                break

    if not town_code9 and township_spatial is not None:
        thit = township_spatial.find_container(geom)
        if thit:
            town_code9, tmeta = thit
            if not raw_town_name:
                raw_town_name = tmeta["name"]
            if not county_code6 and len(town_code9) >= 6:
                county_code6 = town_code9[:6]

    # If still no town_code9 but we have raw_town_name & county_code6, resolve via NBS 2024/hist
    if not town_code9 and raw_town_name and county_code6:
        _, resolved_tcode, resolved_tname, _ = nbs.verify_village_or_township(
            "", raw_town_name, 4, county_code6=county_code6
        )
        if resolved_tcode.isdigit() and len(resolved_tcode) == 9:
            town_code9 = resolved_tcode
            raw_town_name = resolved_tname

    # Verify target leaf unit (ADM5 or ADM4) against NBS
    if level == 5:
        v_status, final_vcode, final_vname, v_detail = nbs.verify_village_or_township(
            raw_vill_code, raw_vill_name, 5, county_code6=county_code6, township_code9=town_code9
        )
        if not town_code9 and final_vcode.isdigit() and len(final_vcode) == 12:
            town_code9 = final_vcode[:9]
        if not county_code6 and final_vcode.isdigit() and len(final_vcode) >= 6:
            county_code6 = final_vcode[:6]
    else:
        v_status, final_tcode, final_tname, v_detail = nbs.verify_village_or_township(
            town_code9 or raw_vill_code,
            raw_town_name or raw_vill_name,
            4,
            county_code6=county_code6,
        )
        if final_tcode.isdigit() and len(final_tcode) >= 9:
            town_code9 = final_tcode[:9]
        if final_tname:
            raw_town_name = final_tname
        final_vcode = ""
        final_vname = ""

    # Reconcile parent names from NBS 2024 / Tianditu / historical NBS
    if not county_code6 and town_code9 and len(town_code9) >= 6:
        county_code6 = town_code9[:6]

    county_entry = nbs.lookup_unit(county_code6) or nbs.lookup_hist(county_code6)
    county_name = (
        county_entry.name
        if county_entry
        else (raw_county_name or county_spatial_name(county_spatial, county_code6) or county_code6 or "未定区县")
    )

    # Resolve city_code (6-digit)
    city_code6 = ""
    if not prov.is_municipality:
        if county_code6 and len(county_code6) == 6 and county_code6[2:4] != "90":
            city_code6 = county_code6[:4] + "00"
        elif raw_city_code.isdigit() and len(raw_city_code) >= 4 and raw_city_code[:2] == p_code[:2]:
            city_code6 = raw_city_code[:4] + "00"
        elif city_spatial.tree is not None:
            chit = city_spatial.find_container(geom)
            if chit:
                city_code6 = chit[0]

    city_entry = nbs.lookup_unit(city_code6) or nbs.lookup_hist(city_code6) if city_code6 else None
    city_name = (
        city_entry.name
        if city_entry
        else (raw_city_name or county_spatial_name(city_spatial, city_code6) or city_code6)
    )

    # Resolve township name cleanly
    town_entry = nbs.lookup_unit(town_code9) or nbs.lookup_hist(town_code9) if town_code9 else None
    town_name = town_entry.name if town_entry else (raw_town_name or town_code9 or f"{county_name}直辖乡镇")

    # Demote placeholder district/township polygons mistakenly tagged as ADM5 (e.g., missing village name falling back to county/town name)
    if level == 5 and (not final_vname or final_vname in (county_name, town_name)) and not (final_vcode.isdigit() and len(final_vcode) == 12):
        level = 4
        final_vcode = ""
        final_vname = ""

    return (
        level,
        city_code6,
        city_name,
        county_code6,
        county_name,
        town_code9,
        town_name,
        final_vcode,
        final_vname,
        v_status,
        v_detail,
    )


def county_spatial_name(lookup: SpatialLookup, code: str) -> str:
    if not code:
        return ""
    for c, _, meta in lookup.items:
        if c == code:
            return meta.get("name", "")
    return ""


def process_standard_or_multi_province(
    prov: ProvinceSpec,
    extract_dir: Path,
    nbs: ProvinceNbsAuthority,
    tianditu_prov_geom,
    tianditu_cities: dict[str, dict],
    tianditu_counties: dict[str, dict],
) -> tuple[list[dict], list[dict], dict, list[dict]]:
    """
    Process a province's shapefiles into canonical leaf records (for ADM4+ADM5)
    and explicit ADM4 records (when separate ADM4 shapefile exists), plus audit stats & issue list.
    """
    shps = find_shps(extract_dir)
    if not shps:
        raise FileNotFoundError(f"No .shp files found in {extract_dir}")

    county_lookup = SpatialLookup([(c, d["geom"], d) for c, d in tianditu_counties.items()])
    city_lookup = SpatialLookup([(c, d["geom"], d) for c, d in tianditu_cities.items()])
    tianditu_county_geoms = {c: d["geom"] for c, d in tianditu_counties.items()}

    audit: dict = {
        "province_code": prov.code,
        "province_name": prov.name_zh,
        "slug": prov.slug,
        "discovered_shapefiles": [str(p.relative_to(extract_dir)) for p in shps],
        "dataset_decisions": [],
        "crs_checks": [],
        "dbf_encoding_stats": {},
        "verification_counts": Counter(),
        "nbs_2024_counts": nbs.counts_2024,
        "geometry_stats": {
            "raw_read": 0,
            "skipped_duplicates": 0,
            "skipped_empty_or_invalid_geom": 0,
            "merged_multipart_records": 0,
            "encoding_corrupted_rows": 0,
        },
    }
    issues: list[dict] = []

    # Determine primary/auxiliary shapefiles per province rules
    primary_shps: list[tuple[Path, int, str]] = []  # (path, level_hint, role)
    supplemental_shps: list[tuple[Path, int, str]] = []
    explicit_adm4_shp: Path | None = None
    zhejiang_fallback_codes: dict[int, str] | None = None

    if prov.slug == "shanghai":
        set2 = [p for p in shps if "第二套" in str(p)]
        set1 = [p for p in shps if "第二套" not in str(p)]
        chosen_shp, crs_rep, evals = choose_best_version(set2 or shps, prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(evals)
        # Special check: if 上海村居边界WGS84.shp was chosen for clean UTF-8 attributes, check if 纠偏 has better geometry!
        jiupian = [p for p in set2 if "纠偏" in p.name]
        non_jiupian = [p for p in set2 if "纠偏" not in p.name]
        if jiupian and non_jiupian:
            j_eval = next((e for e in evals if e["file"] == jiupian[0].name), None)
            nj_eval = next((e for e in evals if e["file"] == non_jiupian[0].name), None)
            if j_eval and nj_eval and j_eval["replacement_char_records_sample"] > 0:
                audit["dataset_decisions"].append(
                    f"Selected {non_jiupian[0].name} over {jiupian[0].name} due to U+FFFD encoding corruption in 纠偏 DBF; CRS corrected via crs_detector ({nj_eval['crs_status']} -> {nj_eval['transform']})."
                )
        for p in set1 + [x for x in set2 if x != chosen_shp]:
            audit["dataset_decisions"].append(f"Skipped duplicate Shanghai dataset: {p.name}")
        primary_shps.append((chosen_shp, 5, "primary_adm5"))

    elif prov.slug in ("neimenggu", "shandong", "jiangxi", "zhejiang"):
        if prov.slug == "shandong":
            pref = [p for p in shps if "修正" in p.name] or shps
            chosen_shp, crs_rep, evals = choose_best_version(pref, prov, tianditu_county_geoms, tianditu_prov_geom)
        elif prov.slug == "jiangxi":
            pref = [p for p in shps if "新" in str(p)] or shps
            chosen_shp, crs_rep, evals = choose_best_version(pref, prov, tianditu_county_geoms, tianditu_prov_geom)
        elif prov.slug == "zhejiang":
            pref = [p for p in shps if "2浙江省村界1" in str(p)] or shps
            chosen_shp, crs_rep, evals = choose_best_version(pref, prov, tianditu_county_geoms, tianditu_prov_geom)
            # Load fallback xzqdm by row index from 1浙江省村界 if 2浙江省村界1 lacks any code
            v1 = [p for p in shps if "1浙江省村界" in str(p)]
            if v1:
                zhejiang_fallback_codes = {}
                for r_i, a_v1, _, _ in iter_shp_records(v1[0]):
                    vc = clean_code_str(pick_field(a_v1, "village_code"))
                    if vc:
                        zhejiang_fallback_codes[r_i] = vc
        else:
            chosen_shp, crs_rep, evals = choose_best_version(shps, prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(evals)
        for p in shps:
            if p != chosen_shp:
                audit["dataset_decisions"].append(f"Skipped duplicate/outdated dataset: {p.relative_to(extract_dir)}")
        primary_shps.append((chosen_shp, 5, "primary_adm5"))

    elif prov.slug == "guangdong":
        prov_wide = [p for p in shps if "全省" in str(p) or "广东省CJ" in p.name]
        city_subs = [p for p in shps if p not in prov_wide]
        chosen_shp, crs_rep, evals = choose_best_version(prov_wide or shps, prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(evals)
        primary_shps.append((chosen_shp, 5, "primary_adm5"))
        for sub in city_subs:
            supplemental_shps.append((sub, 5, "gap_fill_adm5"))

    elif prov.slug == "shaanxi":
        vill_shp = [p for p in shps if "C_陕西省" in p.name]
        town_shp = [p for p in shps if "乡镇" in p.name]
        other_shps = [p for p in shps if p not in vill_shp and p not in town_shp]
        for o in other_shps:
            audit["dataset_decisions"].append(f"Skipped non-ADM4/5 auxiliary boundary layer: {o.name}")
        if town_shp:
            explicit_adm4_shp = town_shp[0]
        if vill_shp:
            _, crs_rep, evals = choose_best_version(vill_shp, prov, tianditu_county_geoms, tianditu_prov_geom)
            audit["crs_checks"].extend(evals)
            primary_shps.append((vill_shp[0], 5, "primary_adm5"))

    elif prov.slug == "heilongjiang":
        prov_cands = [p for p in shps if "黑龙江省村界" in p.name]
        chosen_shp, crs_rep, evals = choose_best_version(prov_cands or shps, prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(evals)
        primary_shps.append((chosen_shp, 5, "primary_adm5"))
        for p in prov_cands:
            if p != chosen_shp:
                audit["dataset_decisions"].append(f"Skipped duplicate Heilongjiang dataset: {p.name}")
        # Farm/forestry sub-areas (ADM5 gap-fills) before bureau-level (ADM4 gap-fills)
        farms = [p for p in shps if any(k in p.name for k in ("林场", "农场", "局场"))]
        bureaus = [p for p in shps if p not in prov_cands and p not in farms]
        for f in farms:
            supplemental_shps.append((f, 5, "gap_fill_forestry_farm"))
        for b in bureaus:
            supplemental_shps.append((b, 4, "gap_fill_forestry_bureau"))

    elif prov.slug == "hongkong":
        subunits = [p for p in shps if "单元区" in p.name]
        constituencies = [p for p in shps if "选区" in p.name and "乡郊" not in p.name]
        districts = [p for p in shps if "行政区划" in p.name]
        others = [p for p in shps if p not in subunits + constituencies + districts]
        for o in others:
            audit["dataset_decisions"].append(f"Skipped auxiliary HK dataset: {o.name}")
        if constituencies:
            explicit_adm4_shp = constituencies[0]
        if subunits:
            primary_shps.append((subunits[0], 5, "hk_tpu_subunit"))
        if districts:
            # Override tianditu_counties with official 18 HK districts if present
            pass

    elif prov.slug == "macau":
        wgs_zones = [p for p in shps if "WGS84" in p.name]
        parishes = [p for p in shps if "行政区划" in p.name]
        grid_zones = [p for p in shps if "方格网" in p.name]
        for g in grid_zones:
            audit["dataset_decisions"].append(f"Skipped Macau local grid projected duplicate: {g.name}")
        if parishes:
            explicit_adm4_shp = parishes[0]
        if wgs_zones:
            primary_shps.append((wgs_zones[0], 5, "macau_statistical_zone"))

    else:
        chosen_shp, crs_rep, evals = choose_best_version(shps, prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(evals)
        primary_shps.append((chosen_shp, 5, "primary_adm5"))

    # Helper: read explicit ADM4 / HK districts / Shaanxi townships if present
    explicit_adm4_records: list[dict] = []
    township_spatial: SpatialLookup | None = None

    if prov.slug == "shaanxi" and explicit_adm4_shp is not None:
        _, t_crs, t_evals = choose_best_version([explicit_adm4_shp], prov, tianditu_county_geoms, tianditu_prov_geom)
        audit["crs_checks"].extend(t_evals)
        t_stats = DbfReadStats()
        t_items = []
        for r_idx, attrs, gdict, bad_enc in iter_shp_records(explicit_adm4_shp, t_stats):
            if not gdict or gdict.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            g = apply_transform_to_geom(shape(gdict), t_crs.recommended_transform)
            g = repair_geometry(g)
            if g is None:
                continue
            tname = pick_field(attrs, "village_name") or pick_field(attrs, "township_name")
            ccode = ""
            cname = ""
            chit = county_lookup.find_container(g)
            if chit:
                ccode = chit[0]
                cname = chit[1].get("name", "")
            _, tcode9, resolved_tname, _ = nbs.verify_village_or_township("", tname, 4, county_code6=ccode)
            if not tcode9 or not tcode9.isdigit():
                tcode9 = f"{ccode or '610000'}T{r_idx:04d}"
            elif not ccode and len(tcode9) >= 6:
                ccode = tcode9[:6]
            c_entry = (nbs.lookup_unit(ccode) or nbs.lookup_hist(ccode)) if ccode else None
            if c_entry:
                cname = c_entry.name
            ci_code = f"{ccode[:4]}00" if (ccode and len(ccode) == 6 and ccode[2:4] != "90") else ""
            ci_entry = (nbs.lookup_unit(ci_code) or nbs.lookup_hist(ci_code)) if ci_code else None
            ci_name = ci_entry.name if ci_entry else county_spatial_name(city_lookup, ci_code)
            t_items.append((tcode9, g, {"name": resolved_tname or tname, "county_code": ccode, "attrs": attrs}))
            explicit_adm4_records.append({
                "level": 4,
                "city_code": ci_code,
                "city_name": ci_name,
                "county_code": ccode,
                "county_name": cname,
                "town_code": tcode9,
                "town_name": resolved_tname or tname,
                "geom": g,
            })
        township_spatial = SpatialLookup(t_items)
        audit["dbf_encoding_stats"][explicit_adm4_shp.name] = {
            "total_records": t_stats.total_records,
            "deleted_records": t_stats.deleted_records,
            "utf8_values": t_stats.utf8_values,
            "gbk_fallback_values": t_stats.gbk_fallback_values,
            "replacement_char_records": t_stats.replacement_char_records,
            "truncated_header_fields": sorted(set(t_stats.truncated_header_fields)),
        }

    elif prov.slug == "hongkong":
        # Load 18 Districts for ADM3 spatial join
        hk_dist_items = []
        dist_shp = [p for p in shps if "行政区划" in p.name]
        if dist_shp:
            for r_idx, attrs, gdict, _ in iter_shp_records(dist_shp[0]):
                if not gdict or gdict.get("type") not in ("Polygon", "MultiPolygon"):
                    continue
                g = repair_geometry(shape(gdict))
                if g is None:
                    continue
                dcode = sanitize_ascii_code(clean_code_str(attrs.get("AREA_CODE") or attrs.get("CSDI_ADMIN") or f"HKD{r_idx:02d}"), f"HKD{r_idx:02d}")
                dname = str(attrs.get("NAME_TC") or attrs.get("NAME_EN") or dcode).strip()
                hk_dist_items.append((dcode, g, {"name": dname, "name_en": str(attrs.get("NAME_EN") or "").strip()}))
        if hk_dist_items:
            county_lookup = SpatialLookup(hk_dist_items)
        if explicit_adm4_shp is not None:
            t_items = []
            for r_idx, attrs, gdict, _ in iter_shp_records(explicit_adm4_shp):
                if not gdict or gdict.get("type") not in ("Polygon", "MultiPolygon"):
                    continue
                g = repair_geometry(shape(gdict))
                if g is None:
                    continue
                cacode = sanitize_ascii_code(clean_code_str(attrs.get("CACODE") or f"HKC{r_idx:04d}"), f"HKC{r_idx:04d}")
                cname = str(attrs.get("CNAME") or attrs.get("ENAME") or cacode).strip()
                ename = str(attrs.get("ENAME") or "").strip()
                dhit = county_lookup.find_container(g)
                dcode, dname = (dhit[0], dhit[1]["name"]) if dhit else ("810000", "香港")
                t_items.append((cacode, g, {"name": cname, "name_en": ename, "county_code": dcode, "county_name": dname}))
                explicit_adm4_records.append({
                    "level": 4,
                    "town_code": cacode,
                    "town_name": cname,
                    "town_name_en": ename,
                    "county_code": dcode,
                    "county_name": dname,
                    "geom": g,
                })
            township_spatial = SpatialLookup(t_items)

    elif prov.slug == "macau" and explicit_adm4_shp is not None:
        t_items = []
        for r_idx, attrs, gdict, _ in iter_shp_records(explicit_adm4_shp):
            if not gdict or gdict.get("type") not in ("Polygon", "MultiPolygon"):
                continue
            g = repair_geometry(shape(gdict))
            if g is None:
                continue
            cname = str(attrs.get("CNAME") or attrs.get("PNAME") or f"MO_P{r_idx:02d}").strip()
            pname = str(attrs.get("PNAME") or "").strip()
            pcode = f"8201{r_idx + 1:02d}"
            t_items.append((pcode, g, {"name": cname, "name_en": pname or fallback_en_name(cname, pcode)}))
            explicit_adm4_records.append({
                "level": 4,
                "town_code": pcode,
                "town_name": cname,
                "town_name_en": pname or fallback_en_name(cname, pcode),
                "county_code": "820100",
                "county_name": "澳门半岛及离岛",
                "geom": g,
            })
        township_spatial = SpatialLookup(t_items)

    # Read primary + supplemental shapefiles
    leaf_rows: list[dict] = []
    primary_cov_geoms: list[tuple[str, object, dict]] = []
    primary_cov_lookup: SpatialLookup | None = None

    def _ingest_shp(shp_path: Path, level_hint: int, role: str, check_overlap: bool) -> None:
        nonlocal primary_cov_lookup
        _, crs_rep, evals = choose_best_version([shp_path], prov, tianditu_county_geoms, tianditu_prov_geom)
        if role != "primary_adm5":
            audit["crs_checks"].extend(evals)
        stats = DbfReadStats()
        for r_idx, attrs, gdict, bad_enc in iter_shp_records(shp_path, stats):
            audit["geometry_stats"]["raw_read"] += 1
            if bad_enc:
                audit["geometry_stats"]["encoding_corrupted_rows"] += 1
            if not gdict or gdict.get("type") not in ("Polygon", "MultiPolygon"):
                audit["geometry_stats"]["skipped_empty_or_invalid_geom"] += 1
                continue
            try:
                raw_g = shape(gdict)
            except Exception:
                audit["geometry_stats"]["skipped_empty_or_invalid_geom"] += 1
                continue
            if crs_rep.recommended_transform != "identity":
                raw_g = apply_transform_to_geom(raw_g, crs_rep.recommended_transform)
            geom = repair_geometry(raw_g)
            if geom is None:
                audit["geometry_stats"]["skipped_empty_or_invalid_geom"] += 1
                issues.append({
                    "source_file": shp_path.name,
                    "row": r_idx,
                    "category": "INVALID_GEOMETRY",
                    "raw_code": clean_code_str(pick_field(attrs, "village_code")),
                    "raw_name": pick_field(attrs, "village_name"),
                    "detail": "Degenerate or irreparable geometry dropped",
                })
                continue

            if check_overlap and primary_cov_lookup is not None and primary_cov_lookup.is_covered(geom):
                audit["geometry_stats"]["skipped_duplicates"] += 1
                continue

            if prov.is_sar:
                # Special SAR handling (HK / MO)
                if prov.slug == "hongkong":
                    tpu = clean_code_str(attrs.get("TPU") or "")
                    sub = clean_code_str(attrs.get("Subunit") or "")
                    vcode = sanitize_ascii_code(f"{tpu}_{sub}" if sub else (tpu or f"HKU{r_idx:04d}"), f"HKU{r_idx:04d}")
                    vname = f"TPU {tpu} ({sub})" if sub else vcode
                    thit = township_spatial.find_container(geom) if township_spatial else None
                    tcode, tmeta = thit if thit else ("HKC_OTHER", {"name": "其他选区", "name_en": "Other Constituency", "county_code": "810000", "county_name": "香港"})
                    ccode = tmeta.get("county_code", "810000")
                    cname = tmeta.get("county_name", "香港")
                    leaf_rows.append({
                        "level": 5, "city_code": "", "city_name": "",
                        "county_code": ccode, "county_name": cname,
                        "town_code": tcode, "town_name": tmeta["name"], "town_name_en": tmeta.get("name_en"),
                        "vill_code": vcode, "vill_name": vname, "vill_name_en": vname,
                        "scheme_t": "hk_eac", "scheme_v": "hk_plan_tpu",
                        "geom": geom, "status": "SAR_OFFICIAL_SCHEMA",
                    })
                    audit["verification_counts"]["SAR_OFFICIAL_SCHEMA"] += 1
                else:
                    zona = sanitize_ascii_code(clean_code_str(attrs.get("ZONA") or f"MOZ{r_idx:02d}"), f"MOZ{r_idx:02d}")
                    vname = str(attrs.get("CNAME") or attrs.get("PNAME") or zona).strip()
                    vename = str(attrs.get("PNAME") or "").strip() or fallback_en_name(vname, zona)
                    thit = township_spatial.find_container(geom) if township_spatial else None
                    tcode, tmeta = thit if thit else ("820100", {"name": "澳门堂区", "name_en": "Macao Parish"})
                    leaf_rows.append({
                        "level": 5, "city_code": "", "city_name": "",
                        "county_code": "820100", "county_name": "澳门特别行政区",
                        "town_code": tcode, "town_name": tmeta["name"], "town_name_en": tmeta.get("name_en"),
                        "vill_code": zona, "vill_name": vname, "vill_name_en": vename,
                        "scheme_t": "mo_parish", "scheme_v": "mo_dsec",
                        "geom": geom, "status": "SAR_OFFICIAL_SCHEMA",
                    })
                    audit["verification_counts"]["SAR_OFFICIAL_SCHEMA"] += 1
            else:
                (
                    lvl, city_c, city_n, county_c, county_n,
                    town_c, town_n, vill_c, vill_n, status, detail,
                ) = infer_admin_hierarchy_for_record(
                    prov, attrs, geom, nbs, county_lookup, city_lookup, township_spatial,
                    level_hint, zhejiang_fallback_codes=zhejiang_fallback_codes if role == "primary_adm5" else None, row_idx=r_idx,
                    tianditu_county_keys=set(tianditu_counties.keys()),
                )
                if bad_enc and status == "INVALID_OR_UNVERIFIED":
                    status = "ENCODING_CORRUPTED"
                audit["verification_counts"][status] += 1
                if status not in ("VERIFIED_EXACT", "VERIFIED_NAME_NORMALIZED"):
                    issues.append({
                        "source_file": shp_path.name,
                        "row": r_idx,
                        "category": status,
                        "raw_code": clean_code_str(pick_field(attrs, "village_code")),
                        "raw_name": pick_field(attrs, "village_name"),
                        "resolved_code": vill_c or town_c,
                        "resolved_name": vill_n or town_n,
                        "detail": json.dumps(detail, ensure_ascii=False),
                    })
                leaf_rows.append({
                    "level": lvl,
                    "city_code": city_c, "city_name": city_n,
                    "county_code": county_c, "county_name": county_n,
                    "town_code": town_c, "town_name": town_n,
                    "vill_code": vill_c, "vill_name": vill_n,
                    "scheme_t": "gb10114", "scheme_v": "gb10114",
                    "geom": geom, "status": status,
                })

            if role == "primary_adm5" and supplemental_shps:
                primary_cov_geoms.append((str(r_idx), geom, {}))

        audit["dbf_encoding_stats"][shp_path.name] = {
            "total_records": stats.total_records,
            "deleted_records": stats.deleted_records,
            "utf8_values": stats.utf8_values,
            "gbk_fallback_values": stats.gbk_fallback_values,
            "replacement_char_records": stats.replacement_char_records,
            "truncated_header_fields": sorted(set(stats.truncated_header_fields)),
        }
        if role == "primary_adm5" and supplemental_shps:
            primary_cov_lookup = SpatialLookup(primary_cov_geoms)

    for shp_path, lvl_hint, role in primary_shps:
        _ingest_shp(shp_path, lvl_hint, role, check_overlap=False)
    for shp_path, lvl_hint, role in supplemental_shps:
        _ingest_shp(shp_path, lvl_hint, role, check_overlap=True)
        # Update coverage lookup progressively so bureaus don't overlap farms
        if supplemental_shps and len(leaf_rows) > len(primary_cov_geoms):
            primary_cov_lookup = SpatialLookup([(str(i), r["geom"], {}) for i, r in enumerate(leaf_rows)])

    # Fill uncovered explicit ADM4 townships/constituencies/parishes into leaf_rows at level 4
    if explicit_adm4_records:
        cov_tree = SpatialLookup([(str(i), r["geom"], {}) for i, r in enumerate(leaf_rows)])
        for er in explicit_adm4_records:
            if not cov_tree.is_covered(er["geom"], area_ratio_threshold=0.15):
                leaf_rows.append({
                    "level": 4,
                    "city_code": er.get("city_code", ""),
                    "city_name": er.get("city_name", ""),
                    "county_code": er.get("county_code", ""),
                    "county_name": er.get("county_name", ""),
                    "town_code": er["town_code"],
                    "town_name": er["town_name"],
                    "town_name_en": er.get("town_name_en"),
                    "vill_code": "", "vill_name": "",
                    "scheme_t": "hk_eac" if prov.slug == "hongkong" else ("mo_parish" if prov.slug == "macau" else "gb10114"),
                    "scheme_v": "gb10114",
                    "geom": er["geom"],
                    "status": "ADM4_GAP_FILL",
                })

    audit["verification_counts"] = dict(audit["verification_counts"])
    return leaf_rows, explicit_adm4_records, audit, issues


def stream_canonical_geojson_and_i18n(
    prov: ProvinceSpec,
    rows: list[dict],
    mode: str,  # "adm4_adm5" or "adm4"
    audit: dict,
    out_geojson: Path,
) -> tuple[int, dict]:
    """
    Stream Schema 1 GeoJSON features directly to `out_geojson` using C-level `shapely.to_geojson`
    (zero Python coordinate-tuple dicts in RAM) and build the hierarchical Chinese i18n subtree.
    """
    reg = CanonicalUnitRegistry()
    adm0_unit = reg.intern("COUNTRY_CN", "CN", "iso3166-1", "中国", "China", "Country")
    adm1_unit = reg.intern(f"CN_{prov.code}", prov.code, "gb2260", prov.name_zh, prov.name_en, "Province")

    grouped: dict[str, list[dict]] = defaultdict(list)
    for idx, r in enumerate(rows):
        if mode == "adm4":
            tcode = sanitize_ascii_code(r.get("town_code") or "", "")
            if tcode:
                gkey = f"t:{tcode}"
            else:
                gkey = f"tn:{r.get('county_code') or prov.code}:{r.get('town_name') or idx}"
        else:
            if r["level"] == 5:
                vcode = sanitize_ascii_code(r.get("vill_code") or "", "")
                if vcode and not vcode.endswith("000") and len(vcode) >= 9:
                    gkey = f"v:{vcode}"
                else:
                    gkey = f"vu:{idx}:{vcode or r.get('vill_name')}"
            else:
                tcode = sanitize_ascii_code(r.get("town_code") or "", "")
                gkey = f"t:{tcode or idx}"
        grouped[gkey].append(r)

    feature_count = 0
    used_sids: set[str] = set()
    zh_tree: dict = {
        "COUNTRY_CN": {
            "name": "中国",
            "iso": "CN",
            "adm1": {
                f"CN_{prov.code}": {
                    "name": prov.name_zh,
                    "code_scheme": "gb2260",
                    "code": prov.code,
                }
            },
        }
    }
    prov_node = zh_tree["COUNTRY_CN"]["adm1"][f"CN_{prov.code}"]

    with out_geojson.open("w", encoding="utf-8") as fh:
        fh.write('{"type":"FeatureCollection","features":[')
        for gkey, grp in grouped.items():
            first = grp[0]
            if len(grp) == 1:
                geom = first["geom"]
            else:
                audit["geometry_stats"]["merged_multipart_records"] += len(grp) - 1
                geom = repair_geometry(unary_union([item["geom"] for item in grp]))
                if geom is None:
                    continue

            # ADM2 (skip for municipalities and SARs)
            adm2_unit = None
            if not prov.is_municipality and not prov.is_sar:
                c2_raw = sanitize_ascii_code(first.get("city_code") or "", "")
                if c2_raw and len(c2_raw) == 6:
                    c2_sid = f"CN_{c2_raw}"
                    c2_name = first.get("city_name") or c2_raw
                    adm2_unit = reg.intern(c2_sid, c2_raw, "gb2260", c2_name, None, "Prefecture-level city")

            # ADM3 (omit redundant ADM3 for Macau SAR where parishes sit directly under SAR)
            adm3_unit = None
            c3_raw = sanitize_ascii_code(first.get("county_code") or "", "")
            if c3_raw and prov.slug != "macau":
                c3_sid = f"CN_{c3_raw}"
                c3_name = first.get("county_name") or c3_raw
                c3_scheme = "hk_district" if prov.slug == "hongkong" else "gb2260"
                adm3_unit = reg.intern(c3_sid, c3_raw, c3_scheme, c3_name, None, "District/County")

            # ADM4
            c4_raw = sanitize_ascii_code(first.get("town_code") or "", "")
            if not c4_raw:
                c4_raw = f"{c3_raw or prov.code}T{feature_count + 1:04d}"
            c4_sid = f"CN_{c4_raw}"
            c4_name = (first.get("town_name") or "").strip() or c4_raw
            c4_scheme = first.get("scheme_t") or "gb10114"
            adm4_unit = reg.intern(c4_sid, c4_raw, c4_scheme, c4_name, first.get("town_name_en"), "Township/Subdistrict")

            # ADM5
            adm5_unit = None
            if mode == "adm4_adm5" and first["level"] == 5:
                c5_raw = sanitize_ascii_code(first.get("vill_code") or "", "")
                if not c5_raw:
                    c5_raw = f"{c4_raw}V{feature_count + 1:04d}"
                c5_sid_base = f"CN_{c5_raw}"
                if c5_sid_base == c4_sid:
                    c5_sid_base = f"{c5_sid_base}_V"
                c5_sid = _make_unique_sid(c5_sid_base, used_sids)
                c5_name = (first.get("vill_name") or "").strip() or c5_raw
                c5_scheme = first.get("scheme_v") or "gb10114"
                adm5_unit = reg.intern(c5_sid, c5_raw, c5_scheme, c5_name, first.get("vill_name_en"), "Village/Community")
                leaf_sid = c5_sid
                source_id = f"cvb:{c5_raw}"
            else:
                leaf_sid = _make_unique_sid(c4_sid, used_sids)
                if leaf_sid != c4_sid:
                    adm4_unit = reg.intern(leaf_sid, c4_raw, c4_scheme, c4_name, first.get("town_name_en"), "Township/Subdistrict")
                source_id = f"cvb:{c4_raw}"

            props = {
                "schema_version": 1,
                "stable_id": leaf_sid,
                "source_id": source_id,
                "adm0": adm0_unit,
                "adm1": adm1_unit,
                "adm2": adm2_unit,
                "adm3": adm3_unit,
                "adm4": adm4_unit,
            }
            if adm5_unit is not None:
                props["adm5"] = adm5_unit

            if feature_count > 0:
                fh.write(",")
            fh.write('\n{"type":"Feature","properties":')
            fh.write(json.dumps(props, ensure_ascii=False, separators=(",", ":")))
            fh.write(',"geometry":')
            fh.write(shapely_to_geojson(geom))
            fh.write("}")
            feature_count += 1

            # Populate zh_tree hierarchy
            curr_node = prov_node
            for lvl_key, u_obj in (("adm2", adm2_unit), ("adm3", adm3_unit), ("adm4", adm4_unit), ("adm5", adm5_unit)):
                if u_obj is not None:
                    children = curr_node.setdefault(lvl_key, {})
                    curr_node = children.setdefault(
                        u_obj["stable_id"],
                        {
                            "name": u_obj["name"]["zh"],
                            "code_scheme": u_obj["code_scheme"],
                            "code": u_obj["code"],
                        },
                    )
        fh.write("]}\n")

    return feature_count, zh_tree


def write_i18n_pack(out_dir: Path, zh_tree: dict) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    pack = {
        "schema_version": 1,
        "identity_schema": 1,
        "lang": "zh",
        "adm0": zh_tree,
    }
    zh_path = out_dir / "zh.json"
    zh_bytes = (json.dumps(pack, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    zh_path.write_bytes(zh_bytes)

    def _count_nodes(node: dict) -> int:
        c = 1
        for k in ("adm1", "adm2", "adm3", "adm4", "adm5"):
            for child in (node.get(k) or {}).values():
                c += _count_nodes(child)
        return c

    entries_count = sum(_count_nodes(v) for v in zh_tree.values())
    manifest = {
        "schema_version": 1,
        "identity_schema": 1,
        "languages": {
            "zh": {
                "file": "zh.json",
                "size_bytes": len(zh_bytes),
                "sha256": hashlib.sha256(zh_bytes).hexdigest(),
                "entries_count": entries_count,
            }
        },
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_fgb_builder_and_verify(geojson_path: Path, fgb_path: Path, i18n_dir: Path) -> None:
    fgb_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["TERRABOUND_THREADS"] = "1"
    subprocess.run(
        [str(BIN_BUILDER), "--input", str(geojson_path), "--output", str(fgb_path)],
        check=True,
        env=env,
    )
    subprocess.run(
        [str(BIN_CLI), "info", "--mode", "mmap", "--data", str(fgb_path), "--i18n", str(i18n_dir)],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
    )


def merge_zh_trees(trees: list[dict]) -> dict:
    merged: dict = {}

    def _merge_node(dst: dict, src: dict) -> None:
        for k in ("name", "iso", "code_scheme", "code"):
            if k in src and k not in dst:
                dst[k] = src[k]
        for lvl in ("adm1", "adm2", "adm3", "adm4", "adm5"):
            if lvl in src:
                dst_children = dst.setdefault(lvl, {})
                for sid, c_node in src[lvl].items():
                    if sid not in dst_children:
                        dst_children[sid] = {}
                    _merge_node(dst_children[sid], c_node)

    for t in trees:
        for sid, node in t.items():
            if sid not in merged:
                merged[sid] = {}
            _merge_node(merged[sid], node)
    return merged


def process_one_province(prov: ProvinceSpec, manifest: dict) -> dict:
    t0 = time.time()
    res_info = check_host_resources()
    log(f"=== Starting {prov.code} {prov.name_zh} ({prov.slug}) | host mem={res_info['mem_used_pct']}% disk_free={res_info['disk_free_gb']}GB ===")

    extract_dir = download_and_extract_province(prov, manifest)
    prov_work = WORK_DIR / prov.slug
    try:
        nbs = ProvinceNbsAuthority(prov.code, REF_DIR / "nbs")
        tianditu_prov_geom, tianditu_cities, tianditu_counties = load_tianditu_for_province(prov.code)

        leaf_rows, explicit_adm4_records, audit, issues = process_standard_or_multi_province(
            prov, extract_dir, nbs, tianditu_prov_geom, tianditu_cities, tianditu_counties
        )
        del nbs, tianditu_prov_geom, tianditu_cities, tianditu_counties
        gc.collect()

        # Write issues CSV immediately so we don't hold issues list during FGB build
        rep_dir = OUT_DIR / "reports/provinces"
        rep_dir.mkdir(parents=True, exist_ok=True)
        with (rep_dir / f"{prov.code}_{prov.slug}_issues.csv").open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(
                fh,
                fieldnames=["source_file", "row", "category", "raw_code", "raw_name", "resolved_code", "resolved_name", "detail"],
            )
            writer.writeheader()
            for item in issues:
                writer.writerow(item)
        del issues
        gc.collect()

        # Stream ADM4+ADM5 leaf GeoJSON + i18n (zero in-RAM GeoJSON dict list)
        gj_adm45 = prov_work / f"{prov.slug}_adm4_adm5.geojson"
        fgb_adm45 = OUT_DIR / "fgb/adm4_adm5" / f"{prov.code}_{prov.slug}_adm4_adm5.fgb"
        i18n_adm45 = OUT_DIR / "i18n/per_province" / f"{prov.code}_{prov.slug}_adm4_adm5"
        n_adm45, zh_adm45 = stream_canonical_geojson_and_i18n(prov, leaf_rows, "adm4_adm5", audit, gj_adm45)
        write_i18n_pack(i18n_adm45, zh_adm45)
        del zh_adm45
        gc.collect()

        # Stream ADM4 dissolved (or explicit ADM4) GeoJSON + i18n, then free ALL Python geometries BEFORE running Rust FGBbuilder
        adm4_source_rows = leaf_rows
        if explicit_adm4_records and prov.slug in ("hongkong", "macau", "shaanxi"):
            exp_codes = {r["town_code"] for r in explicit_adm4_records if r.get("town_code")}
            adm4_source_rows = []
            for er in explicit_adm4_records:
                adm4_source_rows.append({
                    "level": 4,
                    "city_code": er.get("city_code", ""),
                    "city_name": er.get("city_name", ""),
                    "county_code": er.get("county_code", ""),
                    "county_name": er.get("county_name", ""),
                    "town_code": er["town_code"],
                    "town_name": er["town_name"],
                    "town_name_en": er.get("town_name_en"),
                    "scheme_t": "hk_eac" if prov.slug == "hongkong" else ("mo_parish" if prov.slug == "macau" else "gb10114"),
                    "geom": er["geom"],
                })
            for lr in leaf_rows:
                if lr.get("town_code") and lr["town_code"] not in exp_codes:
                    adm4_source_rows.append(lr)

        gj_adm4 = prov_work / f"{prov.slug}_adm4.geojson"
        fgb_adm4 = OUT_DIR / "fgb/adm4" / f"{prov.code}_{prov.slug}_adm4.fgb"
        i18n_adm4 = OUT_DIR / "i18n/per_province" / f"{prov.code}_{prov.slug}_adm4"
        n_adm4, zh_adm4 = stream_canonical_geojson_and_i18n(prov, adm4_source_rows, "adm4", audit, gj_adm4)
        write_i18n_pack(i18n_adm4, zh_adm4)

        del zh_adm4, leaf_rows, adm4_source_rows, explicit_adm4_records
        shutil.rmtree(extract_dir, ignore_errors=True)
        gc.collect()

        run_fgb_builder_and_verify(gj_adm45, fgb_adm45, i18n_adm45)
        gj_adm45.unlink(missing_ok=True)

        run_fgb_builder_and_verify(gj_adm4, fgb_adm4, i18n_adm4)
        gj_adm4.unlink(missing_ok=True)

        audit["output_stats"] = {
            "adm4_features": n_adm4,
            "adm4_adm5_features": n_adm45,
            "adm4_fgb_bytes": fgb_adm4.stat().st_size,
            "adm4_adm5_fgb_bytes": fgb_adm45.stat().st_size,
            "elapsed_sec": round(time.time() - t0, 2),
        }

        (rep_dir / f"{prov.code}_{prov.slug}_audit.json").write_text(
            json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

        log(
            f"=== Finished {prov.slug}: ADM4={n_adm4} ({fgb_adm4.stat().st_size/1e6:.2f}MB), "
            f"ADM4+5={n_adm45} ({fgb_adm45.stat().st_size/1e6:.2f}MB) in {audit['output_stats']['elapsed_sec']}s ==="
        )
        return audit
    finally:
        shutil.rmtree(prov_work, ignore_errors=True)
        gc.collect()


def finalize_national_artifacts() -> None:
    """Merge all completed per-province zh.json files and generate national verification report."""
    per_prov_i18n = OUT_DIR / "i18n/per_province"
    for kind, target_dir in (
        ("adm4", OUT_DIR / "i18n/china_adm4"),
        ("adm4_adm5", OUT_DIR / "i18n/china_adm4_adm5"),
    ):
        trees = []
        for p in PROVINCES:
            zh_file = per_prov_i18n / f"{p.code}_{p.slug}_{kind}/zh.json"
            if zh_file.is_file():
                data = json.loads(zh_file.read_text(encoding="utf-8"))
                trees.append(data["adm0"])
        if trees:
            merged = merge_zh_trees(trees)
            write_i18n_pack(target_dir, merged)
            log(f"Merged national {kind} Chinese i18n pack from {len(trees)} provinces -> {target_dir}")

    # National report aggregation
    rep_dir = OUT_DIR / "reports/provinces"
    audits = []
    totals = Counter()
    verify_totals = Counter()
    crs_summary = []
    encoding_summary = []

    for p in PROVINCES:
        af = rep_dir / f"{p.code}_{p.slug}_audit.json"
        if not af.is_file():
            continue
        a = json.loads(af.read_text(encoding="utf-8"))
        audits.append(a)
        for k, v in a.get("output_stats", {}).items():
            if isinstance(v, (int, float)):
                totals[k] += v
        for k, v in a.get("geometry_stats", {}).items():
            totals[f"geom_{k}"] += v
        for k, v in a.get("verification_counts", {}).items():
            verify_totals[k] += v
        for c in a.get("crs_checks", []):
            if c.get("crs_status") != "WGS84_VERIFIED":
                crs_summary.append({"province": p.name_zh, **c})
        for fname, est in a.get("dbf_encoding_stats", {}).items():
            if est.get("gbk_fallback_values", 0) > 0 or est.get("replacement_char_records", 0) > 0 or est.get("truncated_header_fields"):
                encoding_summary.append({"province": p.name_zh, "file": fname, **est})

    summary = {
        "provinces_completed": len(audits),
        "totals": dict(totals),
        "verification_totals": dict(verify_totals),
        "crs_anomalies": crs_summary,
        "encoding_anomalies": encoding_summary,
        "provinces": audits,
    }
    (OUT_DIR / "reports/china_verification_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    lines = [
        "# 中国全国村级行政边界（ADM4 & ADM4+ADM5）加工与权威核验报告",
        "",
        f"- 完成省级单位数：**{len(audits)} / 33**",
        f"- 原始读取要素总数：**{totals['geom_raw_read']:,}**",
        f"- 去重跳过要素数：**{totals['geom_skipped_duplicates']:,}**",
        f"- 退化/无效几何剔除数：**{totals['geom_skipped_empty_or_invalid_geom']:,}**",
        f"- 飞地/多部分同码合并数：**{totals['geom_merged_multipart_records']:,}**",
        f"- 产出 ADM4 FGB 要素总数：**{totals['adm4_features']:,}**（共 {totals['adm4_fgb_bytes']/1e9:.2f} GB）",
        f"- 产出 ADM4+ADM5 FGB 要素总数：**{totals['adm4_adm5_features']:,}**（共 {totals['adm4_adm5_fgb_bytes']/1e9:.2f} GB）",
        "",
        "## 一、国家权威标准（2024 及 2010–2023 历史统计用区划代码）核验汇总",
        "",
        "| 核验类别 | 记录数 | 说明 |",
        "|---|---:|---|",
    ]
    desc_map = {
        "VERIFIED_EXACT": "代码与名称与 2024 国家统计局标准完全一致",
        "VERIFIED_NAME_NORMALIZED": "代码一致，名称经标准化后缀/空格对齐 2024 官方全称",
        "RENAMED_IN_AUTHORITY": "代码在 2024 权威库存在但名称已更名，已按官方标准名称更新",
        "CODE_REMAPPED_BY_NAME": "原代码缺失或已变更，按所属区县/乡镇名称唯一映射对齐 2024 标准代码",
        "ABOLISHED_OR_MERGED": "2024 权威库已撤并，但在 2010–2023 历史权威库中存在；已保留历史边界防空洞",
        "INVALID_OR_UNVERIFIED": "未匹配到 2010–2024 权威代码（如农林场、开发区、新建社区或异常编码），保留有效边界并记入明细",
        "ENCODING_CORRUPTED": "原始 DBF 存在不可逆替换字符（U+FFFD）且未匹配权威库",
        "SAR_OFFICIAL_SCHEMA": "香港/澳门按特区官方选区/堂区/统计区体系核验（国家统计局 5 级库仅覆盖内地 31 省）",
        "ADM4_GAP_FILL": "无下级村级划分区域，由对应 ADM4 乡镇边界自动补齐叶子覆盖",
    }
    for k, v in sorted(verify_totals.items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{k}` | {v:,} | {desc_map.get(k, '')} |")

    lines.extend([
        "",
        "## 二、“伪 WGS84”（GCJ-02 / BD-09）偏移检测与纠偏结果",
        "",
    ])
    if crs_summary:
        lines.append("| 省份 | 数据集 | 检测状态 | 执行变换 | 原始中位误差(m) | 纠偏后中位误差(m) |")
        lines.append("|---|---|---|---|---:|---:|")
        for c in crs_summary:
            meds = c.get("median_errors_m") or {}
            t = c.get("transform", "identity")
            lines.append(
                f"| {c['province']} | `{c['file']}` | `{c['crs_status']}` | `{t}` | "
                f"{meds.get('identity', '-')} | {meds.get(t, '-')} |"
            )
    else:
        lines.append("所有检测到的数据集均为标准 WGS84（无显著 GCJ-02/BD-09 偏移）。")

    lines.extend([
        "",
        "## 三、DBF 编码问题与字段截断处理汇总",
        "",
        "| 省份 | 数据集 | GBK回退字段值 | 含U+FFFD记录数 | 截断恢复字段数 |",
        "|---|---|---:|---:|---:|",
    ])
    for e in encoding_summary:
        lines.append(
            f"| {e['province']} | `{e['file']}` | {e.get('gbk_fallback_values', 0):,} | "
            f"{e.get('replacement_char_records', 0):,} | {len(e.get('truncated_header_fields', []))} |"
        )

    lines.extend([
        "",
        "## 四、分省处理与核验明细",
        "",
        "| 省代码 | 省份 | ADM4 要素 | ADM4+5 要素 | 耗时(s) | 精确/规范匹配 | 更名/重映射 | 已撤并 | 未核验/特区 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for a in audits:
        vc = a.get("verification_counts", {})
        os_ = a.get("output_stats", {})
        exact_n = vc.get("VERIFIED_EXACT", 0) + vc.get("VERIFIED_NAME_NORMALIZED", 0)
        remap_n = vc.get("RENAMED_IN_AUTHORITY", 0) + vc.get("CODE_REMAPPED_BY_NAME", 0)
        abol_n = vc.get("ABOLISHED_OR_MERGED", 0)
        unver_n = vc.get("INVALID_OR_UNVERIFIED", 0) + vc.get("ENCODING_CORRUPTED", 0) + vc.get("SAR_OFFICIAL_SCHEMA", 0)
        lines.append(
            f"| {a['province_code']} | {a['province_name']} | {os_.get('adm4_features', 0):,} | "
            f"{os_.get('adm4_adm5_features', 0):,} | {os_.get('elapsed_sec', 0)} | "
            f"{exact_n:,} | {remap_n:,} | {abol_n:,} | {unver_n:,} |"
        )

    (OUT_DIR / "reports/china_verification_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    log("Generated national verification summary JSON and Markdown report.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provinces", help="Comma-separated province slugs (default: all 33)")
    parser.add_argument("--resume", action="store_true", help="Skip provinces already marked done in state/progress.json")
    parser.add_argument("--finalize-only", action="store_true", help="Only merge national i18n and summary reports")
    args = parser.parse_args()

    if args.finalize_only:
        finalize_national_artifacts()
        return

    manifest = json.loads((REF_DIR / "cvb_manifest.json").read_text(encoding="utf-8"))
    progress_file = STATE_DIR / "progress.json"
    progress = json.loads(progress_file.read_text(encoding="utf-8")) if progress_file.is_file() else {"completed": {}, "failed": {}}

    targets = PROVINCES
    if args.provinces:
        slugs = [s.strip() for s in args.provinces.split(",") if s.strip()]
        targets = [PROVINCES_BY_SLUG[s] for s in slugs]

    for prov in targets:
        if args.resume and prov.slug in progress.get("completed", {}):
            log(f"Skipping completed province: {prov.slug}")
            continue
        try:
            audit = process_one_province(prov, manifest)
            progress.setdefault("completed", {})[prov.slug] = audit["output_stats"]
            progress.get("failed", {}).pop(prov.slug, None)
        except Exception as err:
            log(f"ERROR processing {prov.slug}: {err}")
            progress.setdefault("failed", {})[prov.slug] = str(err)
            progress_file.write_text(json.dumps(progress, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            raise
        progress_file.write_text(json.dumps(progress, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    finalize_national_artifacts()


if __name__ == "__main__":
    main()
