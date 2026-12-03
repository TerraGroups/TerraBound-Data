#!/usr/bin/env python3
"""
Repair anomalies in compiled China ADM4/ADM5 FGB files, verify & align ADM0-ADM3
boundaries against TerraBound's canonical ADM0-ADM3 dataset (plus NBS 2024 + 2010-2023),
complete missing/synthetic ADM4 attributes spatially, dissolve consistent ADM4 FGBs,
emit read-only `.tbidx` sidecar indexes, and refresh Chinese i18n packs & audit reports.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import gc
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import time
from typing import Optional

import fiona
from shapely import from_wkb, to_wkb
from shapely.geometry import Point, shape
from shapely.ops import unary_union
from shapely.strtree import STRtree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from authority import (
    ProvinceNbsAuthority,
    fallback_en_name,
    norm_zh_name,
    repair_utf8_gbk_mojibake,
)
from process_china_villages import (
    BIN_BUILDER,
    BIN_CLI,
    BASE_DIR,
    CanonicalUnitRegistry,
    OUT_DIR,
    REF_DIR,
    STATE_DIR,
    WORK_DIR,
    check_host_resources,
    log,
    merge_zh_trees,
    repair_geometry,
    sanitize_ascii_code,
    write_i18n_pack,
)
from province_rules import PROVINCES, PROVINCES_BY_SLUG, ProvinceSpec


ADM03_GEOJSON = REF_DIR / "adm0_adm3/china_adm0_adm3.geojson"
REPAIR_PROGRESS_FILE = STATE_DIR / "repair_progress.json"
REPAIR_REPORT_MD = OUT_DIR / "reports/china_verification_report.md"
REPAIR_SUMMARY_JSON = OUT_DIR / "reports/china_verification_summary.json"
BUCKET_COUNT = 16
GAP_PLACEHOLDER_NAMES = {"", "未分配-缝隙", "缝隙", "未分配", "空白", "待定", "无"}


class Adm03Reference:
    """In-memory spatial + code index over TerraBound's canonical CN ADM0-ADM3 dataset and Tianditu fallback."""

    def __init__(self, adm03_path: Path, tianditu_county_path: Path) -> None:
        self.adm0_unit: dict = {
            "stable_id": "COUNTRY_CN",
            "code_scheme": "iso3166-1",
            "code": "CN",
            "name": {"zh": "中国", "en": "China"},
            "local_type": "Country",
        }
        self.by_adm3: dict[str, dict] = {}
        self.by_prov: dict[str, list[dict]] = defaultdict(list)
        self.all_entries: list[dict] = []
        geoms: list = []

        data = json.loads(adm03_path.read_text(encoding="utf-8"))
        for feat in data.get("features", []):
            props = feat.get("properties") or {}
            if props.get("adm0"):
                self.adm0_unit = props["adm0"]
            adm3 = props.get("adm3")
            if not adm3 or not adm3.get("code"):
                continue
            c3 = str(adm3["code"]).strip()
            g = shape(feat["geometry"])
            if not g.is_valid:
                g = g.buffer(0)
            entry = {
                "c3": c3,
                "p2": c3[:2],
                "adm1": props.get("adm1"),
                "adm2": props.get("adm2"),
                "adm3": adm3,
                "geom": g,
            }
            self.by_adm3[c3] = entry
            self.by_prov[c3[:2]].append(entry)
            self.all_entries.append(entry)
            geoms.append(g)

        self.tree = STRtree(geoms)

        # Per-province sub-trees for fast nearest fallback inside the target province
        self.prov_trees: dict[str, tuple[STRtree, list[dict]]] = {}
        for p2, entries in self.by_prov.items():
            self.prov_trees[p2] = (STRtree([e["geom"] for e in entries]), entries)

        # Tianditu county fallback (useful along reclaimed coastline where generalized l3 slightly misses shore)
        self.tdt_entries: list[dict] = []
        tdt_geoms: list = []
        if tianditu_county_path.is_file():
            tdt = json.loads(tianditu_county_path.read_text(encoding="utf-8"))
            for feat in tdt.get("features", []):
                pr = feat.get("properties") or {}
                gb = str(pr.get("gb", "")).strip()
                if gb.startswith("156") and len(gb) == 9:
                    gb = gb[3:]
                if not gb or len(gb) != 6 or not gb.isdigit():
                    continue
                g = shape(feat["geometry"])
                if not g.is_valid:
                    g = g.buffer(0)
                self.tdt_entries.append({"c3": gb, "p2": gb[:2], "name": str(pr.get("name") or ""), "geom": g})
                tdt_geoms.append(g)
        self.tdt_tree = STRtree(tdt_geoms) if tdt_geoms else None

    def find_spatial_c3(self, pt: Point, prefer_p2: str = "") -> tuple[str, str]:
        """Return (county_code6, source_tag) containing or nearest to `pt`."""
        hits_same: list[tuple[str, str]] = []
        hits_other: list[tuple[str, str]] = []
        for idx in self.tree.query(pt):
            e = self.all_entries[int(idx)]
            if e["geom"].covers(pt):
                if prefer_p2 and e["p2"] == prefer_p2:
                    hits_same.append((e["c3"], "l3_covers"))
                else:
                    hits_other.append((e["c3"], "l3_covers_other_prov"))
        if hits_same:
            return hits_same[0]

        # Try Tianditu within same province before accepting another province or snapping
        if self.tdt_tree is not None:
            for idx in self.tdt_tree.query(pt):
                e = self.tdt_entries[int(idx)]
                if e["geom"].covers(pt) and (not prefer_p2 or e["p2"] == prefer_p2):
                    return e["c3"], "tdt_covers"

        if hits_other and not prefer_p2:
            return hits_other[0]

        # Coastline / shoreline nearest fallback within same province (up to ~0.04 deg)
        if prefer_p2 and prefer_p2 in self.prov_trees:
            ptree, pentries = self.prov_trees[prefer_p2]
            nearest_idx = int(ptree.nearest(pt))
            ne = pentries[nearest_idx]
            if ne["geom"].distance(pt) <= 0.04:
                return ne["c3"], "l3_nearest_prov"

        if hits_other:
            return hits_other[0]

        nearest_idx = int(self.tree.nearest(pt))
        ne = self.all_entries[nearest_idx]
        if ne["geom"].distance(pt) <= 0.04:
            return ne["c3"], "l3_nearest_global"
        return "", ""

    def overlap_ratio(self, geom, c3: str) -> float:
        entry = self.by_adm3.get(c3)
        if entry is None:
            return 0.0
        area = geom.area
        if area <= 0.0:
            return 0.0
        try:
            inter = geom.intersection(entry["geom"])
            return inter.area / area
        except Exception:
            return 0.0


def _geom_to_geojson_str(geom_obj) -> str:
    if hasattr(geom_obj, "__geo_interface__"):
        return json.dumps(geom_obj.__geo_interface__, separators=(",", ":"))
    return json.dumps(geom_obj, separators=(",", ":"))


def _clean_text(s: Optional[str], stats: Counter) -> str:
    txt = str(s or "").strip()
    fixed, changed = repair_utf8_gbk_mojibake(txt)
    if changed:
        stats["mojibake_repaired"] += 1
    return fixed


def _normalize_c5(raw_c5: str, stats: Counter) -> str:
    c5 = sanitize_ascii_code(raw_c5, "")
    if len(c5) == 19 and c5.isdigit():
        stats["len19_seen"] += 1
        if c5.endswith("0000000"):
            stats["len19_normalized"] += 1
            return c5[:12]
        return c5[:12]
    return c5


def _build_canonical_parents(
    prov: ProvinceSpec,
    c3: str,
    raw_c2: str,
    raw_n2: str,
    raw_n3: str,
    adm03_ref: Adm03Reference,
    nbs: ProvinceNbsAuthority,
    reg: CanonicalUnitRegistry,
) -> tuple[dict, dict, Optional[dict], Optional[dict]]:
    adm0_obj = adm03_ref.adm0_unit
    reg.units.setdefault(adm0_obj["stable_id"], adm0_obj)

    ref_e = adm03_ref.by_adm3.get(c3)
    if ref_e and ref_e.get("adm1"):
        adm1_obj = ref_e["adm1"]
        reg.units.setdefault(adm1_obj["stable_id"], adm1_obj)
    else:
        adm1_obj = reg.intern(
            f"CN_{prov.code}", prov.code, "gb2260", prov.name_zh, prov.name_en, "Province"
        )

    adm2_obj = None
    if not prov.is_municipality and (not prov.is_sar or prov.slug == "macau"):
        if ref_e and ref_e.get("adm2"):
            a2 = ref_e["adm2"]
            adm2_obj = reg.intern(
                a2["stable_id"],
                a2["code"],
                a2.get("code_scheme", "gb2260"),
                a2["name"]["zh"],
                a2["name"].get("en"),
                a2.get("local_type", "Prefecture-level city"),
            )
        else:
            c2 = ""
            if c3 and len(c3) == 6 and c3.isdigit() and c3[2:4] != "90":
                c2 = c3[:4] + "00"
            elif raw_c2 and len(raw_c2) == 6 and raw_c2.isdigit():
                c2 = raw_c2
            if c2:
                e2 = nbs.lookup_unit(c2) or nbs.lookup_hist(c2)
                n2 = e2.name if e2 else (raw_n2 or c2)
                adm2_obj = reg.intern(f"CN_{c2}", c2, "gb2260", n2, None, "Prefecture-level city")

    adm3_obj = None
    if c3:
        if ref_e and ref_e.get("adm3"):
            a3 = ref_e["adm3"]
            adm3_obj = reg.intern(
                a3["stable_id"],
                a3["code"],
                a3.get("code_scheme", "gb2260"),
                a3["name"]["zh"],
                a3["name"].get("en"),
                a3.get("local_type", "District/County"),
            )
        else:
            e3 = nbs.lookup_unit(c3) or nbs.lookup_hist(c3)
            n3 = e3.name if e3 else (raw_n3 or c3)
            adm3_obj = reg.intern(f"CN_{c3}", c3, "gb2260", n3, None, "District/County")

    return adm0_obj, adm1_obj, adm2_obj, adm3_obj


def _make_props(
    leaf_sid: str,
    source_id: str,
    adm0_obj: dict,
    adm1_obj: dict,
    adm2_obj: Optional[dict],
    adm3_obj: Optional[dict],
    adm4_obj: dict,
    adm5_obj: Optional[dict],
) -> dict:
    props = {
        "schema_version": 1,
        "stable_id": leaf_sid,
        "source_id": source_id,
        "adm0": adm0_obj,
        "adm1": adm1_obj,
        "adm2": adm2_obj,
        "adm3": adm3_obj,
        "adm4": adm4_obj,
    }
    if adm5_obj is not None:
        props["adm5"] = adm5_obj
    return props


def _record_zh_tree(zh_tree: dict, prov: ProvinceSpec, adm2_obj, adm3_obj, adm4_obj, adm5_obj) -> None:
    prov_node = zh_tree["COUNTRY_CN"]["adm1"][f"CN_{prov.code}"]
    curr = prov_node
    for lvl_key, u_obj in (("adm2", adm2_obj), ("adm3", adm3_obj), ("adm4", adm4_obj), ("adm5", adm5_obj)):
        if u_obj is not None:
            children = curr.setdefault(lvl_key, {})
            curr = children.setdefault(
                u_obj["stable_id"],
                {
                    "name": u_obj["name"]["zh"],
                    "code_scheme": u_obj["code_scheme"],
                    "code": u_obj["code"],
                },
            )


def _init_zh_tree(prov: ProvinceSpec, adm03_ref: Adm03Reference) -> dict:
    return {
        "COUNTRY_CN": {
            "name": adm03_ref.adm0_unit["name"]["zh"],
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


def _compile_and_verify_fgb(geojson_path: Path, out_fgb: Path, i18n_dir: Path) -> None:
    env = os.environ.copy()
    env["TERRABOUND_THREADS"] = "1"
    work_fgb = geojson_path.with_suffix(".fgb")
    work_tbidx = geojson_path.with_suffix(".tbidx")
    for p in (work_fgb, work_tbidx):
        p.unlink(missing_ok=True)
    subprocess.run(
        [
            str(BIN_BUILDER),
            "--input",
            str(geojson_path),
            "--output",
            str(work_fgb),
            "--build-sidecar-index",
        ],
        check=True,
        env=env,
    )
    subprocess.run(
        [str(BIN_CLI), "info", "--mode", "mmap", "--data", str(work_fgb), "--i18n", str(i18n_dir)],
        check=True,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    out_fgb.parent.mkdir(parents=True, exist_ok=True)
    os.replace(work_fgb, out_fgb)
    os.replace(work_tbidx, out_fgb.with_suffix(".tbidx"))


def _repair_explicit_adm4_fgb(
    prov: ProvinceSpec,
    adm4_fgb: Path,
    prov_work: Path,
    adm03_ref: Adm03Reference,
    nbs: ProvinceNbsAuthority,
    i18n_adm4_dir: Path,
    stats: Counter,
) -> tuple[int, int]:
    """Repair existing explicit ADM4 FGB (shaanxi, hongkong, macau) and emit .tbidx."""
    reg = CanonicalUnitRegistry()
    zh_tree = _init_zh_tree(prov, adm03_ref)
    gj_path = prov_work / f"{prov.slug}_adm4.geojson"
    used_sids: set[str] = set()
    written = 0

    with fiona.open(str(adm4_fgb)) as src, gj_path.open("w", encoding="utf-8") as fh:
        fh.write('{"type":"FeatureCollection","features":[')
        for idx, feat in enumerate(src):
            pr = json.loads(feat["properties"]["properties"])
            geom = shape(feat["geometry"])
            rep_pt = geom.representative_point()
            a2 = pr.get("adm2") or {}
            a3 = pr.get("adm3") or {}
            a4 = pr.get("adm4") or {}

            raw_c3 = sanitize_ascii_code(a3.get("code", ""), "")
            raw_n3 = _clean_text((a3.get("name") or {}).get("zh", ""), stats)
            raw_c4 = sanitize_ascii_code(a4.get("code", ""), "")
            raw_n4 = _clean_text((a4.get("name") or {}).get("zh", ""), stats)
            raw_n4_en = (a4.get("name") or {}).get("en")
            c4_scheme = a4.get("code_scheme") or "gb10114"

            spatial_c3, _ = adm03_ref.find_spatial_c3(rep_pt, prefer_p2=prov.code[:2])
            if prov.slug == "hongkong":
                c3 = spatial_c3 if spatial_c3.startswith("81") else "810101"
                if c3 != raw_c3:
                    stats["sar_adm3_aligned_to_l3"] += 1
            elif prov.slug == "macau":
                c3 = "820000"
                stats["sar_adm3_aligned_to_l3"] += 1
            else:
                # Shaanxi explicit ADM4
                is_valid_c3 = bool(nbs.lookup_unit(raw_c3) or (raw_c3 in adm03_ref.by_adm3 and raw_c3[:2] == prov.code[:2]))
                if is_valid_c3:
                    c3 = raw_c3
                elif spatial_c3.startswith(prov.code[:2]):
                    c3 = spatial_c3
                    stats["adm3_repaired_from_boundary"] += 1
                else:
                    c3 = raw_c3 or prov.code
                _, resolved_c4, resolved_n4, _ = nbs.verify_village_or_township(raw_c4, raw_n4, 4, county_code6=c3)
                if resolved_c4:
                    raw_c4 = resolved_c4
                if resolved_n4:
                    raw_n4 = resolved_n4
                if raw_c4.isdigit() and len(raw_c4) >= 6 and raw_c4[:2] == prov.code[:2] and nbs.lookup_unit(raw_c4[:6]):
                    c3 = raw_c4[:6]

            adm0_obj, adm1_obj, adm2_obj, adm3_obj = _build_canonical_parents(
                prov, c3, sanitize_ascii_code(a2.get("code", ""), ""),
                _clean_text((a2.get("name") or {}).get("zh", ""), stats), raw_n3, adm03_ref, nbs, reg
            )
            c4 = sanitize_ascii_code(raw_c4, f"{c3 or prov.code}T{idx + 1:04d}")
            n4 = raw_n4 or c4
            base_sid = f"CN_{c4}"
            sid = base_sid
            seq = 2
            while sid in used_sids:
                sid = f"CN_{c4}_{seq}"
                seq += 1
            used_sids.add(sid)

            adm4_obj = reg.intern(sid, c4, c4_scheme, n4, raw_n4_en, "Township/Subdistrict")
            props = _make_props(sid, pr.get("source_id") or f"cvb:{c4}", adm0_obj, adm1_obj, adm2_obj, adm3_obj, adm4_obj, None)
            if written > 0:
                fh.write(",")
            fh.write('\n{"type":"Feature","properties":')
            fh.write(json.dumps(props, ensure_ascii=False, separators=(",", ":")))
            fh.write(',"geometry":')
            fh.write(_geom_to_geojson_str(feat["geometry"]))
            fh.write("}")
            written += 1
            _record_zh_tree(zh_tree, prov, adm2_obj, adm3_obj, adm4_obj, None)
        fh.write("]}\n")

    write_i18n_pack(i18n_adm4_dir, zh_tree)
    _compile_and_verify_fgb(gj_path, adm4_fgb, i18n_adm4_dir)
    gj_path.unlink(missing_ok=True)
    return written, adm4_fgb.stat().st_size


def repair_one_province(prov: ProvinceSpec, adm03_ref: Adm03Reference) -> dict:
    t0 = time.time()
    res_info = check_host_resources()
    log(
        f"=== Repairing {prov.code} {prov.name_zh} ({prov.slug}) "
        f"| mem={res_info['mem_used_pct']}% disk_free={res_info['disk_free_gb']}GB ==="
    )

    fgb_adm45 = OUT_DIR / "fgb/adm4_adm5" / f"{prov.code}_{prov.slug}_adm4_adm5.fgb"
    fgb_adm4 = OUT_DIR / "fgb/adm4" / f"{prov.code}_{prov.slug}_adm4.fgb"
    if not fgb_adm45.is_file():
        raise FileNotFoundError(f"Missing input FGB: {fgb_adm45}")

    prov_work = WORK_DIR / prov.slug
    shutil.rmtree(prov_work, ignore_errors=True)
    prov_work.mkdir(parents=True, exist_ok=True)

    stats: Counter = Counter()
    before_anomalies: Counter = Counter()
    after_anomalies: Counter = Counter()
    verify_counts: Counter = Counter()
    issues: list[dict] = []

    try:
        nbs = ProvinceNbsAuthority(prov.code, REF_DIR / "nbs")

        # ---------- PASS A: Streaming metadata + ADM0-ADM3 spatial boundary verification ----------
        records_meta: list[dict] = []
        with fiona.open(str(fgb_adm45)) as src:
            for idx, feat in enumerate(src):
                pr = json.loads(feat["properties"]["properties"])
                before_anomalies["total"] += 1
                raw_sid = pr.get("stable_id", "")
                a2 = pr.get("adm2") or {}
                a3 = pr.get("adm3") or {}
                a4 = pr.get("adm4") or {}
                a5 = pr.get("adm5")

                if "__dup" in raw_sid:
                    before_anomalies["dup_sid"] += 1
                raw_c2 = sanitize_ascii_code(a2.get("code", ""), "")
                raw_n2 = _clean_text((a2.get("name") or {}).get("zh", ""), stats)
                raw_c3 = sanitize_ascii_code(a3.get("code", ""), "")
                raw_n3 = _clean_text((a3.get("name") or {}).get("zh", ""), stats)
                raw_c4 = sanitize_ascii_code(a4.get("code", ""), "")
                raw_n4 = _clean_text((a4.get("name") or {}).get("zh", ""), stats)
                raw_c5_orig = sanitize_ascii_code((a5 or {}).get("code", ""), "") if a5 else ""
                raw_n5 = _clean_text(((a5 or {}).get("name") or {}).get("zh", ""), stats) if a5 else ""

                if not raw_c3:
                    before_anomalies["missing_adm3"] += 1
                elif not prov.is_sar and not (nbs.lookup_unit(raw_c3) and nbs.lookup_unit(raw_c3).level == 3):
                    before_anomalies["adm3_not_in_nbs24"] += 1
                if not raw_n3 or raw_n3.isdigit():
                    before_anomalies["adm3_name_bad"] += 1
                if "_T" in raw_c4 or (raw_c4 and not raw_c4.isdigit() and not prov.is_sar):
                    before_anomalies["adm4_synthetic"] += 1
                if not raw_n4 or raw_n4.isdigit() or "直辖乡镇" in raw_n4:
                    before_anomalies["adm4_name_bad"] += 1
                if len(raw_c5_orig) == 19:
                    before_anomalies["adm5_len19"] += 1
                if raw_c5_orig and not prov.is_sar and (len(raw_c5_orig) != 12 or not raw_c5_orig.isdigit()):
                    before_anomalies["adm5_nonstd_code"] += 1
                if raw_c5_orig and len(raw_c5_orig) == 12 and raw_c5_orig.isdigit():
                    if raw_c4 and raw_c5_orig[:9] != raw_c4:
                        before_anomalies["adm5_adm4_prefix_mismatch"] += 1
                    if raw_c3 and raw_c5_orig[:6] != raw_c3:
                        before_anomalies["adm5_adm3_prefix_mismatch"] += 1

                geom = shape(feat["geometry"])
                if not geom.is_valid:
                    geom = geom.buffer(0)
                rep_pt = geom.representative_point()
                rep_x, rep_y = float(rep_pt.x), float(rep_pt.y)
                spatial_c3, spatial_src = adm03_ref.find_spatial_c3(rep_pt, prefer_p2=prov.code[:2])

                if prov.is_sar:
                    if prov.slug == "hongkong":
                        c3 = spatial_c3 if spatial_c3.startswith("81") else "810101"
                        if c3 != raw_c3:
                            stats["sar_adm3_aligned_to_l3"] += 1
                    else:
                        c3 = "820000"
                        if c3 != raw_c3:
                            stats["sar_adm3_aligned_to_l3"] += 1
                    level = 5 if a5 is not None else 4
                    records_meta.append({
                        "idx": idx,
                        "level": level,
                        "raw_sid": raw_sid,
                        "source_id": pr.get("source_id", ""),
                        "c2": raw_c2, "n2": raw_n2,
                        "c3": c3, "n3": "",
                        "c4": raw_c4, "n4": raw_n4, "n4_en": (a4.get("name") or {}).get("en"),
                        "scheme_t": a4.get("code_scheme") or ("hk_eac" if prov.slug == "hongkong" else "mo_parish"),
                        "c5": raw_c5_orig, "n5": raw_n5, "n5_en": ((a5 or {}).get("name") or {}).get("en"),
                        "scheme_v": (a5 or {}).get("code_scheme") or ("hk_plan_tpu" if prov.slug == "hongkong" else "mo_dsec"),
                        "rep_x": rep_x, "rep_y": rep_y,
                        "adm4_verified": True,
                        "status": "SAR_OFFICIAL_SCHEMA",
                    })
                    verify_counts["SAR_OFFICIAL_SCHEMA"] += 1
                    continue

                # Mainland 31 provinces
                raw_c5 = _normalize_c5(raw_c5_orig, stats) if a5 is not None else ""
                level = 5 if a5 is not None else 4

                # Normalize special placeholder/gap names & 000-ending township codes misclassified as ADM5
                if level == 5 and raw_c5.isdigit() and len(raw_c5) == 12 and raw_c5.endswith("000"):
                    if not raw_n5 or raw_n5 in GAP_PLACEHOLDER_NAMES or norm_zh_name(raw_n5) == norm_zh_name(raw_n4):
                        level = 4
                        if not raw_c4 or not raw_c4.isdigit():
                            raw_c4 = raw_c5[:9]
                        if not raw_n4 or raw_n4 in GAP_PLACEHOLDER_NAMES or raw_n4.isdigit():
                            raw_n4 = raw_n5
                        raw_c5, raw_n5 = "", ""
                        stats["demoted_township_from_adm5"] += 1
                if level == 5 and raw_n5 in GAP_PLACEHOLDER_NAMES and not (raw_c5.isdigit() and len(raw_c5) == 12 and nbs.lookup_unit(raw_c5)):
                    level = 4
                    raw_c5, raw_n5 = "", ""
                    stats["demoted_gap_to_adm4"] += 1

                # Boundary verification for ADM3
                claimed_entry24 = nbs.lookup_unit(raw_c3) if raw_c3 else None
                claimed_valid24 = bool(claimed_entry24 and claimed_entry24.level == 3)
                same_prov_sp = bool(spatial_c3 and spatial_c3[:2] == prov.code[:2])

                c3 = raw_c3
                boundary_note = ""
                if not raw_c3 or not claimed_valid24:
                    if same_prov_sp:
                        c3 = spatial_c3
                        stats["adm3_repaired_from_boundary"] += 1
                        boundary_note = "OLD_COUNTY_UPDATED_BY_BOUNDARY" if raw_c3 else "ADM3_COMPLETED_BY_BOUNDARY"
                elif same_prov_sp and spatial_c3 != raw_c3:
                    # Both are in same province; check overlap ratio unless it's a verified NBS24 village under raw_c3
                    v24_raw = nbs.lookup_unit(raw_c5) if (len(raw_c5) == 12 and raw_c5.isdigit()) else None
                    if v24_raw and v24_raw.code12[:6] == raw_c3:
                        c3 = raw_c3
                        stats["adm3_kept_verified_nbs_over_border"] += 1
                    else:
                        r_claimed = adm03_ref.overlap_ratio(geom, raw_c3)
                        r_spatial = adm03_ref.overlap_ratio(geom, spatial_c3)
                        if r_claimed >= 0.15:
                            c3 = raw_c3
                            stats["adm3_border_sliver_kept"] += 1
                        elif r_spatial >= 0.50:
                            c3 = spatial_c3
                            stats["adm3_corrected_by_boundary"] += 1
                            boundary_note = f"ADM3_CORRECTED_BY_BOUNDARY:{raw_c3}->{spatial_c3}"
                        else:
                            issues.append({
                                "source_file": fgb_adm45.name,
                                "row": idx,
                                "category": "ADM3_BOUNDARY_CONFLICT",
                                "raw_code": raw_c3,
                                "raw_name": raw_n3,
                                "resolved_code": spatial_c3,
                                "resolved_name": (adm03_ref.by_adm3.get(spatial_c3) or {}).get("adm3", {}).get("name", {}).get("zh", ""),
                                "detail": f"r_claimed={r_claimed:.2f},r_spatial={r_spatial:.2f}",
                            })
                elif spatial_c3 and spatial_c3[:2] != prov.code[:2]:
                    r_claimed = adm03_ref.overlap_ratio(geom, raw_c3) if raw_c3 in adm03_ref.by_adm3 else 0.0
                    if r_claimed < 0.15:
                        issues.append({
                            "source_file": fgb_adm45.name,
                            "row": idx,
                            "category": "CROSS_PROVINCE_BOUNDARY_CONFLICT",
                            "raw_code": raw_c3,
                            "raw_name": raw_n3,
                            "resolved_code": spatial_c3,
                            "resolved_name": (adm03_ref.by_adm3.get(spatial_c3) or {}).get("adm3", {}).get("name", {}).get("zh", ""),
                            "detail": f"spatial_src={spatial_src},r_claimed={r_claimed:.2f}",
                        })

                # Re-verify ADM4 & ADM5 under boundary-verified c3
                t9_hint = raw_c4 if (raw_c4.isdigit() and len(raw_c4) == 9) else ""
                if (not t9_hint or t9_hint[:6] != c3) and raw_n4 and not raw_n4.isdigit() and "直辖乡镇" not in raw_n4:
                    _, cand_t9, cand_n4, _ = nbs.verify_village_or_township("", raw_n4, 4, county_code6=c3)
                    if cand_t9.isdigit() and len(cand_t9) == 9:
                        t9_hint = cand_t9
                        raw_n4 = cand_n4 or raw_n4

                if level == 5:
                    v_status, final_c5, final_n5, v_det = nbs.verify_village_or_township(
                        raw_c5, raw_n5, 5, county_code6=c3, township_code9=t9_hint
                    )
                    # Strict Parent Cascade when final_c5 is a verified NBS 2024 12-digit village
                    e5_24 = nbs.by_code2024.get(final_c5) if (final_c5.isdigit() and len(final_c5) == 12) else None
                    if e5_24 and e5_24.level == 5:
                        c4 = final_c5[:9]
                        e4_24 = nbs.lookup_unit(c4)
                        n4 = e4_24.name if e4_24 else (raw_n4 or c4)
                        c3_from_v = final_c5[:6]
                        e3_24 = nbs.lookup_unit(c3_from_v)
                        if e3_24 and e3_24.level == 3:
                            c3 = c3_from_v
                        if c4 != raw_c4 or not raw_n4 or raw_n4.isdigit():
                            stats["parent_cascaded_from_adm5"] += 1
                        adm4_ok = True
                    else:
                        # Not in NBS 2024 -> validate ADM4 independently under verified c3
                        t_src_code = t9_hint or (final_c5[:9] if (final_c5.isdigit() and len(final_c5) == 12) else raw_c4)
                        _, tc4, tn4, _ = nbs.verify_village_or_township(t_src_code, raw_n4, 4, county_code6=c3)
                        e4_24 = nbs.lookup_unit(tc4) if (tc4.isdigit() and len(tc4) == 9) else None
                        if e4_24 and e4_24.level == 4 and (not c3 or tc4[:6] == c3 or nbs.lookup_unit(tc4[:6])):
                            c4 = tc4
                            n4 = e4_24.name
                            if nbs.lookup_unit(tc4[:6]):
                                c3 = tc4[:6]
                            adm4_ok = True
                        else:
                            # Keep historical/raw if valid non-placeholder; mark adm4_ok=False for Pass A2 neighbor completion
                            e4_hist = nbs.lookup_hist(tc4) if (tc4.isdigit() and len(tc4) == 9) else None
                            if e4_hist and e4_hist.level == 4 and (not c3 or tc4[:6] == c3):
                                c4, n4 = tc4, e4_hist.name
                                adm4_ok = True
                            else:
                                c4, n4 = raw_c4, raw_n4
                                adm4_ok = False
                else:
                    v_status, final_t4, final_tn4, v_det = nbs.verify_village_or_township(
                        t9_hint or raw_c4, raw_n4, 4, county_code6=c3
                    )
                    final_c5, final_n5 = "", ""
                    e4_24 = nbs.lookup_unit(final_t4) if (final_t4.isdigit() and len(final_t4) == 9) else None
                    if e4_24 and e4_24.level == 4:
                        c4, n4 = final_t4, e4_24.name
                        if nbs.lookup_unit(c4[:6]):
                            c3 = c4[:6]
                        adm4_ok = True
                    else:
                        e4_hist = nbs.lookup_hist(final_t4) if (final_t4.isdigit() and len(final_t4) == 9) else None
                        if e4_hist and e4_hist.level == 4 and (not c3 or final_t4[:6] == c3):
                            c4, n4 = final_t4, e4_hist.name
                            adm4_ok = True
                        else:
                            c4, n4 = raw_c4, raw_n4
                            adm4_ok = False

                records_meta.append({
                    "idx": idx,
                    "level": level,
                    "raw_sid": raw_sid,
                    "source_id": pr.get("source_id", ""),
                    "c2": raw_c2, "n2": raw_n2,
                    "c3": c3, "n3": raw_n3,
                    "c4": c4, "n4": n4, "n4_en": None, "scheme_t": "gb10114",
                    "c5": final_c5, "n5": final_n5, "n5_en": None, "scheme_v": "gb10114",
                    "rep_x": rep_x, "rep_y": rep_y,
                    "adm4_verified": adm4_ok,
                    "status": v_status,
                    "boundary_note": boundary_note,
                    "raw_c5": raw_c5_orig, "raw_n5": raw_n5,
                })

        # ---------- PASS A2: Spatial ADM4 completion using verified neighbor points ----------
        if not prov.is_sar:
            by_c3_anchors: dict[str, list[tuple[Point, str, str]]] = defaultdict(list)
            global_anchors: list[tuple[Point, str, str, str]] = []
            for m in records_meta:
                if m["adm4_verified"] and m["c4"].isdigit() and len(m["c4"]) == 9 and m["c4"] in nbs.by_short2024:
                    pt = Point(m["rep_x"], m["rep_y"])
                    by_c3_anchors[m["c3"]].append((pt, m["c4"], m["n4"]))
                    global_anchors.append((pt, m["c3"], m["c4"], m["n4"]))

            c3_anchor_trees: dict[str, tuple[STRtree, list[tuple[Point, str, str]]]] = {
                k: (STRtree([item[0] for item in items]), items)
                for k, items in by_c3_anchors.items()
            }
            global_tree = STRtree([item[0] for item in global_anchors]) if global_anchors else None

            for m in records_meta:
                if not m["adm4_verified"]:
                    assigned_c4, assigned_n4 = "", ""
                    pt = Point(m["rep_x"], m["rep_y"])
                    if m["c3"] in c3_anchor_trees:
                        tr, items = c3_anchor_trees[m["c3"]]
                        nidx = int(tr.nearest(pt))
                        _, assigned_c4, assigned_n4 = items[nidx]
                    elif global_tree is not None:
                        nidx = int(global_tree.nearest(pt))
                        g_pt, g_c3, g_c4, g_n4 = global_anchors[nidx]
                        if g_pt.distance(pt) <= 0.15:
                            assigned_c4, assigned_n4 = g_c4, g_n4
                            if not m["c3"]:
                                m["c3"] = g_c3
                    if assigned_c4:
                        m["c4"] = assigned_c4
                        m["n4"] = assigned_n4
                        m["adm4_verified"] = True
                        stats["adm4_completed_spatially"] += 1
                        # Re-try ADM5 lookup under newly assigned verified ADM4!
                        if m["level"] == 5 and m["status"] in ("INVALID_OR_UNVERIFIED", "ABOLISHED_OR_MERGED"):
                            st2, fc5, fn5, _ = nbs.verify_village_or_township(
                                m["c5"], m["n5"], 5, county_code6=m["c3"], township_code9=m["c4"]
                            )
                            if st2 in ("CODE_REMAPPED_BY_NAME", "VERIFIED_EXACT", "VERIFIED_NAME_NORMALIZED", "RENAMED_IN_AUTHORITY"):
                                m["status"] = st2
                                m["c5"] = fc5
                                m["n5"] = fn5
                                stats["adm5_recovered_via_spatial_adm4"] += 1
                    elif not m["c4"]:
                        m["c4"] = f"{m['c3'] or prov.code}T0001"
                        m["n4"] = m["n4"] or ((adm03_ref.by_adm3.get(m["c3"]) or {}).get("adm3", {}).get("name", {}).get("zh", "") + "直属区域")
                    elif not m["n4"] or m["n4"].isdigit() or "直辖乡镇" in m["n4"]:
                        e3 = adm03_ref.by_adm3.get(m["c3"])
                        c3_nm = (e3.get("adm3") or {}).get("name", {}).get("zh", "") if e3 else m["c3"]
                        m["n4"] = f"{c3_nm}直属单位"

                # Guarantee clean village code/name if level 5 & still missing/weird
                if m["level"] == 5 and (not m["c5"] or not m["n5"]):
                    m["level"] = 4
                    m["c5"], m["n5"] = "", ""

                verify_counts[m["status"]] += 1
                if m["status"] not in ("VERIFIED_EXACT", "VERIFIED_NAME_NORMALIZED"):
                    issues.append({
                        "source_file": fgb_adm45.name,
                        "row": m["idx"],
                        "category": m["status"],
                        "raw_code": m.get("raw_c5", ""),
                        "raw_name": m.get("raw_n5", ""),
                        "resolved_code": m["c5"] or m["c4"],
                        "resolved_name": m["n5"] or m["n4"],
                        "detail": m.get("boundary_note", ""),
                    })

        # ---------- Deduplication & Deterministic Unique stable_id Assignment ----------
        # Group same canonical code + same normalized name -> merge geometry via unary_union!
        merge_sig_groups: dict[tuple[int, str, str], list[int]] = defaultdict(list)
        for pos_i, m in enumerate(records_meta):
            if m["level"] == 5:
                key_code = sanitize_ascii_code(m["c5"], "")
                key_name = norm_zh_name(m["n5"]) or m["n5"]
                if key_code and (m["status"] != "INVALID_OR_UNVERIFIED" or len(key_code) == 12):
                    merge_sig_groups[(5, key_code, key_name)].append(pos_i)
                else:
                    merge_sig_groups[(5, f"__unique_{pos_i}", key_name)].append(pos_i)
            else:
                key_code = sanitize_ascii_code(m["c4"], "")
                merge_sig_groups[(4, key_code, f"L4_{key_code}")].append(pos_i)

        # Build canonical AdminUnit objects and final unique stable_id per output entity
        reg45 = CanonicalUnitRegistry()
        zh_adm45 = _init_zh_tree(prov, adm03_ref)
        used_sids: set[str] = set()
        row_to_action: dict[int, tuple[str, dict]] = {}  # idx -> ("write" | "merge_head" | "merge_drop", payload)
        merge_groups_by_head: dict[int, list[int]] = {}  # head_idx -> [member_idx...]

        for (_, key_code, _), pos_list in merge_sig_groups.items():
            head_pos = pos_list[0]
            m = records_meta[head_pos]
            adm0_obj, adm1_obj, adm2_obj, adm3_obj = _build_canonical_parents(
                prov, m["c3"], m["c2"], m["n2"], m["n3"], adm03_ref, nbs, reg45
            )
            c4 = sanitize_ascii_code(m["c4"], f"{m['c3'] or prov.code}T0001")
            n4 = m["n4"] or c4
            c4_sid = f"CN_{c4}"
            # Ensure AdminUnit stability on c4_sid
            if c4_sid in reg45.units and reg45.units[c4_sid]["code"] != c4:
                seq = 2
                while f"CN_{c4}_{seq}" in reg45.units and reg45.units[f"CN_{c4}_{seq}"]["code"] != c4:
                    seq += 1
                c4_sid = f"CN_{c4}_{seq}"
            adm4_obj = reg45.intern(c4_sid, c4, m["scheme_t"], n4, m.get("n4_en"), "Township/Subdistrict")

            if m["level"] == 5:
                c5 = sanitize_ascii_code(m["c5"], f"{c4}V{head_pos + 1:04d}")
                n5 = m["n5"] or c5
                base_sid = f"CN_{c5}"
                if base_sid == c4_sid:
                    base_sid = f"{c4}V{head_pos + 1:04d}"
                    base_sid = f"CN_{base_sid}"
                sid = base_sid
                seq = 2
                while sid in used_sids or (adm3_obj and sid == adm3_obj["stable_id"]) or sid == adm1_obj["stable_id"]:
                    sid = f"{base_sid}_{seq}"
                    seq += 1
                used_sids.add(sid)
                adm5_obj = reg45.intern(sid, c5, m["scheme_v"], n5, m.get("n5_en"), "Village/Community")
                source_id = m["source_id"] or f"cvb:{c5}"
            else:
                sid = c4_sid
                seq = 2
                while sid in used_sids or (adm3_obj and sid == adm3_obj["stable_id"]) or sid == adm1_obj["stable_id"]:
                    sid = f"CN_{c4}_L4_{seq}"
                    seq += 1
                used_sids.add(sid)
                if sid != c4_sid:
                    adm4_obj = reg45.intern(sid, c4, m["scheme_t"], n4, m.get("n4_en"), "Township/Subdistrict")
                adm5_obj = None
                source_id = m["source_id"] or f"cvb:{c4}"

            props = _make_props(sid, source_id, adm0_obj, adm1_obj, adm2_obj, adm3_obj, adm4_obj, adm5_obj)
            _record_zh_tree(zh_adm45, prov, adm2_obj, adm3_obj, adm4_obj, adm5_obj)

            # Tally after-repair anomaly metrics
            after_anomalies["total"] += 1
            a3c = (adm3_obj or {}).get("code", "")
            a4c = adm4_obj["code"]
            a4n = adm4_obj["name"]["zh"]
            a5c = (adm5_obj or {}).get("code", "")
            if not a3c:
                after_anomalies["missing_adm3"] += 1
            elif not prov.is_sar and not (nbs.lookup_unit(a3c) and nbs.lookup_unit(a3c).level == 3):
                after_anomalies["adm3_not_in_nbs24"] += 1
            if not (adm3_obj or {}).get("name", {}).get("zh") or a3c == (adm3_obj or {}).get("name", {}).get("zh"):
                after_anomalies["adm3_name_bad"] += 1
            if "_T" in a4c or (not prov.is_sar and not a4c.isdigit()):
                after_anomalies["adm4_synthetic"] += 1
            if not a4n or a4n.isdigit() or "直辖乡镇" in a4n:
                after_anomalies["adm4_name_bad"] += 1
            if len(a5c) == 19:
                after_anomalies["adm5_len19"] += 1
            if not prov.is_sar and a5c and a5c.isdigit() and len(a5c) == 12:
                if a4c and a5c[:9] != a4c:
                    after_anomalies["adm5_adm4_prefix_mismatch"] += 1
                if a3c and a5c[:6] != a3c:
                    after_anomalies["adm5_adm3_prefix_mismatch"] += 1

            member_raw_indices = [records_meta[p]["idx"] for p in pos_list]
            if len(member_raw_indices) == 1:
                row_to_action[member_raw_indices[0]] = ("write", props)
            else:
                stats["duplicate_same_entity_merged"] += len(member_raw_indices) - 1
                head_raw_idx = member_raw_indices[0]
                merge_groups_by_head[head_raw_idx] = member_raw_indices
                for ridx in member_raw_indices:
                    row_to_action[ridx] = ("buffer", {"head": head_raw_idx, "props": props if ridx == head_raw_idx else None})

        # ---------- PASS B: Stream ADM4+ADM5 GeoJSON + Dissolve Spills for ADM4 ----------
        need_dissolve_adm4 = not (prov.is_sar or prov.slug == "shaanxi")
        use_buckets = need_dissolve_adm4 and len(records_meta) > 15000
        bucket_dir = prov_work / "adm4_buckets"
        bucket_files = {}
        if need_dissolve_adm4 and use_buckets:
            bucket_dir.mkdir(parents=True, exist_ok=True)
            for bi in range(BUCKET_COUNT):
                bucket_files[bi] = (bucket_dir / f"b{bi:02d}.bin").open("wb")
        inram_adm4_geoms: dict[str, list] = defaultdict(list)
        adm4_meta_by_key: dict[str, dict] = {}
        buffered_merge_geoms: dict[int, list] = defaultdict(list)

        gj_adm45 = prov_work / f"{prov.slug}_adm4_adm5.geojson"
        written45 = 0
        with fiona.open(str(fgb_adm45)) as src, gj_adm45.open("w", encoding="utf-8") as fh:
            fh.write('{"type":"FeatureCollection","features":[')
            for idx, feat in enumerate(src):
                action, payload = row_to_action[idx]
                if action == "write":
                    props = payload
                    if written45 > 0:
                        fh.write(",")
                    fh.write('\n{"type":"Feature","properties":')
                    fh.write(json.dumps(props, ensure_ascii=False, separators=(",", ":")))
                    fh.write(',"geometry":')
                    fh.write(_geom_to_geojson_str(feat["geometry"]))
                    fh.write("}")
                    written45 += 1

                    if need_dissolve_adm4:
                        c4_key = props["adm4"]["code"]
                        adm4_meta_by_key.setdefault(c4_key, {
                            "adm0": props["adm0"], "adm1": props["adm1"],
                            "adm2": props.get("adm2"), "adm3": props.get("adm3"),
                            "adm4": props["adm4"],
                        })
                        g_shp = shape(feat["geometry"])
                        if use_buckets:
                            wkb = to_wkb(g_shp)
                            kb = c4_key.encode("utf-8")
                            bi = abs(hash(c4_key)) % BUCKET_COUNT
                            bf = bucket_files[bi]
                            bf.write(struct.pack("<HI", len(kb), len(wkb)))
                            bf.write(kb)
                            bf.write(wkb)
                        else:
                            inram_adm4_geoms[c4_key].append(g_shp)
                else:
                    head_idx = payload["head"]
                    buffered_merge_geoms[head_idx].append(shape(feat["geometry"]))
                    if len(buffered_merge_geoms[head_idx]) == len(merge_groups_by_head[head_idx]):
                        head_props = row_to_action[head_idx][1]["props"]
                        merged_g = repair_geometry(unary_union(buffered_merge_geoms.pop(head_idx)))
                        if merged_g is not None:
                            if written45 > 0:
                                fh.write(",")
                            fh.write('\n{"type":"Feature","properties":')
                            fh.write(json.dumps(head_props, ensure_ascii=False, separators=(",", ":")))
                            fh.write(',"geometry":')
                            fh.write(_geom_to_geojson_str(merged_g))
                            fh.write("}")
                            written45 += 1
                            if need_dissolve_adm4:
                                c4_key = head_props["adm4"]["code"]
                                adm4_meta_by_key.setdefault(c4_key, {
                                    "adm0": head_props["adm0"], "adm1": head_props["adm1"],
                                    "adm2": head_props.get("adm2"), "adm3": head_props.get("adm3"),
                                    "adm4": head_props["adm4"],
                                })
                                if use_buckets:
                                    wkb = to_wkb(merged_g)
                                    kb = c4_key.encode("utf-8")
                                    bi = abs(hash(c4_key)) % BUCKET_COUNT
                                    bf = bucket_files[bi]
                                    bf.write(struct.pack("<HI", len(kb), len(wkb)))
                                    bf.write(kb)
                                    bf.write(wkb)
                                else:
                                    inram_adm4_geoms[c4_key].append(merged_g)
            fh.write("]}\n")

        for bf in bucket_files.values():
            bf.close()
        del row_to_action, merge_groups_by_head, buffered_merge_geoms, records_meta, merge_sig_groups
        gc.collect()

        # Write refreshed per-province ADM4+ADM5 Chinese i18n pack and compile FGB + .tbidx
        i18n_adm45_dir = OUT_DIR / "i18n/per_province" / f"{prov.code}_{prov.slug}_adm4_adm5"
        write_i18n_pack(i18n_adm45_dir, zh_adm45)
        del zh_adm45, reg45
        gc.collect()

        _compile_and_verify_fgb(gj_adm45, fgb_adm45, i18n_adm45_dir)
        gj_adm45.unlink(missing_ok=True)
        gc.collect()

        # ---------- PASS C: Build Consistent ADM4 FGB + .tbidx ----------
        i18n_adm4_dir = OUT_DIR / "i18n/per_province" / f"{prov.code}_{prov.slug}_adm4"
        if need_dissolve_adm4:
            gj_adm4 = prov_work / f"{prov.slug}_adm4.geojson"
            zh_adm4 = _init_zh_tree(prov, adm03_ref)
            reg4 = CanonicalUnitRegistry()
            reg4.units[adm03_ref.adm0_unit["stable_id"]] = adm03_ref.adm0_unit
            written4 = 0
            used_adm4_sids: set[str] = set()

            def _emit_adm4_group(fh_out, c4_key: str, glist: list) -> None:
                nonlocal written4
                meta = adm4_meta_by_key[c4_key]
                g_u = repair_geometry(unary_union(glist) if len(glist) > 1 else glist[0])
                if g_u is None:
                    return
                a4_raw = meta["adm4"]
                sid = f"CN_{a4_raw['code']}"
                seq = 2
                a3_obj = meta.get("adm3")
                a1_obj = meta["adm1"]
                while sid in used_adm4_sids or (a3_obj and sid == a3_obj["stable_id"]) or sid == a1_obj["stable_id"]:
                    sid = f"CN_{a4_raw['code']}_{seq}"
                    seq += 1
                used_adm4_sids.add(sid)
                adm4_u = reg4.intern(
                    sid, a4_raw["code"], a4_raw["code_scheme"],
                    a4_raw["name"]["zh"], a4_raw["name"].get("en"), "Township/Subdistrict"
                )
                props = _make_props(
                    sid, f"cvb:{a4_raw['code']}", meta["adm0"], a1_obj,
                    meta.get("adm2"), a3_obj, adm4_u, None
                )
                if written4 > 0:
                    fh_out.write(",")
                fh_out.write('\n{"type":"Feature","properties":')
                fh_out.write(json.dumps(props, ensure_ascii=False, separators=(",", ":")))
                fh_out.write(',"geometry":')
                fh_out.write(_geom_to_geojson_str(g_u))
                fh_out.write("}")
                written4 += 1
                _record_zh_tree(zh_adm4, prov, meta.get("adm2"), a3_obj, adm4_u, None)

            with gj_adm4.open("w", encoding="utf-8") as fh:
                fh.write('{"type":"FeatureCollection","features":[')
                if use_buckets:
                    for bi in range(BUCKET_COUNT):
                        bpath = bucket_dir / f"b{bi:02d}.bin"
                        bmap: dict[str, list] = defaultdict(list)
                        with bpath.open("rb") as bfin:
                            while True:
                                hdr = bfin.read(6)
                                if not hdr:
                                    break
                                klen, wlen = struct.unpack("<HI", hdr)
                                c4_key = bfin.read(klen).decode("utf-8")
                                wkb_bytes = bfin.read(wlen)
                                bmap[c4_key].append(from_wkb(wkb_bytes))
                        bpath.unlink(missing_ok=True)
                        for c4_key, glist in bmap.items():
                            _emit_adm4_group(fh, c4_key, glist)
                        del bmap
                        gc.collect()
                else:
                    for c4_key, glist in inram_adm4_geoms.items():
                        _emit_adm4_group(fh, c4_key, glist)
                    del inram_adm4_geoms
                fh.write("]}\n")

            del adm4_meta_by_key
            gc.collect()
            write_i18n_pack(i18n_adm4_dir, zh_adm4)
            del zh_adm4, reg4
            gc.collect()
            _compile_and_verify_fgb(gj_adm4, fgb_adm4, i18n_adm4_dir)
            gj_adm4.unlink(missing_ok=True)
            adm4_bytes = fgb_adm4.stat().st_size
        else:
            del inram_adm4_geoms, adm4_meta_by_key
            gc.collect()
            written4, adm4_bytes = _repair_explicit_adm4_fgb(
                prov, fgb_adm4, prov_work, adm03_ref, nbs, i18n_adm4_dir, stats
            )

        # Update audit JSON and issues CSV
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

        af = rep_dir / f"{prov.code}_{prov.slug}_audit.json"
        audit = json.loads(af.read_text(encoding="utf-8")) if af.is_file() else {
            "province_code": prov.code, "province_name": prov.name_zh, "slug": prov.slug
        }
        audit["verification_counts"] = dict(verify_counts)
        audit["repair_stats"] = dict(stats)
        audit["before_anomalies"] = dict(before_anomalies)
        audit["after_anomalies"] = dict(after_anomalies)
        audit["output_stats"] = {
            "adm4_features": written4,
            "adm4_adm5_features": written45,
            "adm4_fgb_bytes": adm4_bytes,
            "adm4_adm5_fgb_bytes": fgb_adm45.stat().st_size,
            "adm4_tbidx_bytes": fgb_adm4.with_suffix(".tbidx").stat().st_size,
            "adm4_adm5_tbidx_bytes": fgb_adm45.with_suffix(".tbidx").stat().st_size,
            "elapsed_sec": round(time.time() - t0, 2),
        }
        af.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        log(
            f"=== Repaired {prov.slug}: ADM4={written4} ({adm4_bytes/1e6:.2f}MB), "
            f"ADM4+5={written45} ({fgb_adm45.stat().st_size/1e6:.2f}MB) | "
            f"fixes={dict(stats)} | in {audit['output_stats']['elapsed_sec']}s ==="
        )
        return audit
    finally:
        shutil.rmtree(prov_work, ignore_errors=True)
        gc.collect()


def finalize_repair_reports() -> None:
    per_prov_i18n = OUT_DIR / "i18n/per_province"
    for kind, target_dir in (
        ("adm4", OUT_DIR / "i18n/china_adm4"),
        ("adm4_adm5", OUT_DIR / "i18n/china_adm4_adm5"),
    ):
        trees = []
        for p in PROVINCES:
            zh_file = per_prov_i18n / f"{p.code}_{p.slug}_{kind}/zh.json"
            if zh_file.is_file():
                trees.append(json.loads(zh_file.read_text(encoding="utf-8"))["adm0"])
        if trees:
            merged = merge_zh_trees(trees)
            write_i18n_pack(target_dir, merged)
            log(f"Merged national {kind} Chinese i18n pack from {len(trees)} provinces -> {target_dir}")

    rep_dir = OUT_DIR / "reports/provinces"
    audits = []
    totals = Counter()
    verify_totals = Counter()
    repair_totals = Counter()
    before_totals = Counter()
    after_totals = Counter()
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
        for k, v in a.get("repair_stats", {}).items():
            repair_totals[k] += v
        for k, v in a.get("before_anomalies", {}).items():
            before_totals[k] += v
        for k, v in a.get("after_anomalies", {}).items():
            after_totals[k] += v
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
        "repair_totals": dict(repair_totals),
        "before_anomalies": dict(before_totals),
        "after_anomalies": dict(after_totals),
        "crs_anomalies": crs_summary,
        "encoding_anomalies": encoding_summary,
        "provinces": audits,
    }
    REPAIR_SUMMARY_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# 中国全国村级行政边界（ADM4 & ADM4+ADM5）权威核验、补全修复与旁路索引报告",
        "",
        f"- 完成省级单位数：**{len(audits)} / 33**",
        f"- 原始读取要素总数：**{totals['geom_raw_read']:,}**",
        f"- 产出 ADM4 FGB 要素总数：**{totals['adm4_features']:,}**（FGB 共 {totals['adm4_fgb_bytes']/1e9:.2f} GB，`.tbidx` 共 {totals['adm4_tbidx_bytes']/1e6:.2f} MB）",
        f"- 产出 ADM4+ADM5 FGB 要素总数：**{totals['adm4_adm5_features']:,}**（FGB 共 {totals['adm4_adm5_fgb_bytes']/1e9:.2f} GB，`.tbidx` 共 {totals['adm4_adm5_tbidx_bytes']/1e6:.2f} MB）",
        "",
        "## 一、基于 ADM0–ADM3 边界与 2024 权威库的异常补全效果（修复前 vs 修复后）",
        "",
        "| 异常指标 | 修复前 | 修复后 | 说明 |",
        "|---|---:|---:|---|",
    ]
    anom_desc = [
        ("missing_adm3", "缺失 ADM3 区县信息"),
        ("adm3_name_bad", "ADM3 名称为空或纯数字代码"),
        ("adm3_not_in_nbs24", "ADM3 为已撤并旧区县代码（如 110228 密云县、130182 藁城市、411023 许昌县 等）"),
        ("adm4_synthetic", "ADM4 使用合成临时代码（`*_T*` / 非标准数字）"),
        ("adm4_name_bad", "ADM4 名称缺失、`直辖乡镇` 或纯数字代码"),
        ("adm5_len19", "ADM5 含 19 位地籍后缀编码（未截断至 12 位 GB/T 10114）"),
        ("adm5_adm4_prefix_mismatch", "ADM5 前 9 位与上级 ADM4 代码不一致"),
        ("adm5_adm3_prefix_mismatch", "ADM5 前 6 位与上级 ADM3 代码不一致"),
        ("dup_sid", "存在 `__dup` 后缀重复 ID"),
    ]
    for key, label in anom_desc:
        lines.append(f"| `{key}` | {before_totals.get(key, 0):,} | {after_totals.get(key, 0):,} | {label} |")

    lines.extend([
        "",
        "### 修复操作累计统计",
        "",
        "| 修复动作 | 次数 |",
        "|---|---:|",
    ])
    for k, v in sorted(repair_totals.items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{k}` | {v:,} |")

    lines.extend([
        "",
        "## 二、国家权威标准（2024 及 2010–2023 历史统计用区划代码）核验汇总",
        "",
        "| 核验类别 | 记录数 |",
        "|---|---:|",
    ])
    for k, v in sorted(verify_totals.items(), key=lambda kv: -kv[1]):
        lines.append(f"| `{k}` | {v:,} |")

    lines.extend([
        "",
        "## 三、与基准 ADM0–ADM3（`l3.fgb` / 天地图）缺口说明",
        "",
        "- 原生主库 `l3.fgb` 含全国 `2,890` 个 `ADM3` 多边形（含港澳）。村界数据集未覆盖的 6 个大陆统计单元（福建 `350527 金门县`、海南三沙 `460321 西沙区`/`460322 南沙区`、新疆兵团 `659005 北屯市`/`659011 新星市`/`659012 白杨市`）在叠加模式下由底层主库 `ADM3` 自动无缝兜底。",
        "",
        "## 四、分省处理、补全与 `.tbidx` 明细",
        "",
        "| 省代码 | 省份 | ADM4 要素 | ADM4+5 要素 | `.tbidx` (MB) | ADM3/旧县修正 | 空间补齐ADM4 | GBK错码修复 | 同名合并去重 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ])
    for a in audits:
        os_ = a.get("output_stats", {})
        rs_ = a.get("repair_stats", {})
        tbidx_mb = (os_.get("adm4_tbidx_bytes", 0) + os_.get("adm4_adm5_tbidx_bytes", 0)) / 1e6
        adm3_fix = rs_.get("adm3_repaired_from_boundary", 0) + rs_.get("adm3_corrected_by_boundary", 0) + rs_.get("sar_adm3_aligned_to_l3", 0)
        lines.append(
            f"| {a['province_code']} | {a['province_name']} | {os_.get('adm4_features', 0):,} | "
            f"{os_.get('adm4_adm5_features', 0):,} | {tbidx_mb:.2f} | {adm3_fix:,} | "
            f"{rs_.get('adm4_completed_spatially', 0):,} | {rs_.get('mojibake_repaired', 0):,} | "
            f"{rs_.get('duplicate_same_entity_merged', 0):,} |"
        )

    REPAIR_REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"Generated national repair & audit report -> {REPAIR_REPORT_MD}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provinces", help="Comma-separated province slugs (default: all 33)")
    parser.add_argument("--resume", action="store_true", help="Skip provinces marked done in state/repair_progress.json")
    parser.add_argument("--finalize-only", action="store_true", help="Only regenerate national i18n and summary reports")
    args = parser.parse_args()

    if args.finalize_only:
        finalize_repair_reports()
        return

    log("Loading canonical TerraBound CN ADM0-ADM3 and Tianditu references ...")
    adm03_ref = Adm03Reference(ADM03_GEOJSON, REF_DIR / "tianditu/中国_县.geojson")
    progress = (
        json.loads(REPAIR_PROGRESS_FILE.read_text(encoding="utf-8"))
        if REPAIR_PROGRESS_FILE.is_file()
        else {"completed": {}, "failed": {}}
    )

    targets = PROVINCES
    if args.provinces:
        targets = [PROVINCES_BY_SLUG[s.strip()] for s in args.provinces.split(",") if s.strip()]

    for prov in targets:
        if args.resume and prov.slug in progress.get("completed", {}):
            log(f"Skipping repaired province: {prov.slug}")
            continue
        try:
            audit = repair_one_province(prov, adm03_ref)
            progress.setdefault("completed", {})[prov.slug] = audit["output_stats"]
            progress.get("failed", {}).pop(prov.slug, None)
        except Exception as err:
            log(f"ERROR repairing {prov.slug}: {err}")
            progress.setdefault("failed", {})[prov.slug] = str(err)
            REPAIR_PROGRESS_FILE.write_text(json.dumps(progress, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            raise
        REPAIR_PROGRESS_FILE.write_text(json.dumps(progress, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    finalize_repair_reports()


if __name__ == "__main__":
    main()
