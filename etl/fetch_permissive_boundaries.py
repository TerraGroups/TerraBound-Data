#!/usr/bin/env python3
"""
Download permissively licensed (no Share-Alike) official boundary layers into the
`backfill_boundaries.py --local-backfill-dir` format.

Each source is declared in `etl/config.json` under
`compliance.permissive_backfill.local_sources[]` with its license and attribution, so the
provenance of every polygon stays auditable. Sources whose declared `license` fails the same
permissive gate used for geoBoundaries are refused before anything is downloaded.

Supported providers:
  - `hdx_cod_ab`  : OCHA HDX COD-AB dataset (`dataset`), picking a Shapefile or GeoJSON member
                    from the zipped resource whose file name matches `layer` (regex).
  - `arcgis_query`: ArcGIS REST `.../query` endpoint (TIGERweb, Géorep, ...), paged, `outSR=4326`.
  - `geojson_url` : plain GeoJSON URL (e.g. geo.api.gouv.fr).
  - `zip_url`     : zipped Shapefile/GeoJSON at a direct URL.

Per-source options: `name_fields` (first non-empty wins), `dissolve_by` (merge features sharing
that attribute), `dissolve_name` (merge everything into one feature with this name),
`extra_dissolves` ({new name: [member names]}: also emit the union of those features, e.g. a WOF
atoll record covering several council areas), `placetypes` (WOF placetypes to match),
`exclude_name_regex` (drop features whose name matches),
`where` / `params` for ArcGIS.

Output: `<out>/<ISO2>_<id>.geojson` (properties: `name`, `names`, `country_code`) plus
`<out>/sources.json`, which `backfill_boundaries.py` reads to tag `source` / `license`.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
import zipfile

import requests
from shapely.geometry import mapping, shape
from shapely.ops import unary_union
from shapely.validation import make_valid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backfill_boundaries import HEADERS, is_permissive_gb_license, load_etl_config  # noqa: E402
from shapefile_lite import read_shapefile  # noqa: E402

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_OUT = ROOT / "data" / "wof_raw" / "permissive_boundaries"
HDX_PACKAGE_API = "https://data.humdata.org/api/3/action/package_show"
MANIFEST_NAME = "sources.json"


def _get(sess: requests.Session, url: str, *, params: dict[str, Any] | None = None, timeout: int = 120, retries: int = 6) -> requests.Response:
    """GET with retry on 202/429/5xx (HDX answers 202 while it warms its cache)."""
    last: requests.Response | None = None
    for attempt in range(retries):
        last = sess.get(url, params=params, headers=HEADERS, timeout=timeout)
        if last.status_code == 200:
            return last
        if last.status_code in (202, 429) or last.status_code >= 500:
            time.sleep(min(30, 3 * (attempt + 1)))
            continue
        break
    assert last is not None
    last.raise_for_status()
    raise requests.HTTPError(f"HTTP {last.status_code} for {url}")


def _features_from_zip(content: bytes, layer_regex: str, work_dir: Path) -> list[dict[str, Any]]:
    """Extract the member matching `layer_regex` (and its Shapefile siblings) and read it."""
    pat = re.compile(layer_regex, re.IGNORECASE)
    with zipfile.ZipFile(io.BytesIO(content)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        hits = [n for n in names if pat.search(Path(n).name) and Path(n).suffix.lower() in (".shp", ".geojson", ".json")]
        if not hits:
            raise ValueError(f"No member matching {layer_regex!r}; members: {[Path(n).name for n in names][:20]}")
        member = sorted(hits, key=lambda n: (Path(n).suffix.lower() != ".geojson", len(n)))[0]
        if Path(member).suffix.lower() in (".geojson", ".json"):
            return json.loads(zf.read(member).decode("utf-8")).get("features") or []
        stem = Path(member).with_suffix("").name
        work_dir.mkdir(parents=True, exist_ok=True)
        for n in names:
            if Path(n).with_suffix("").name == stem:
                (work_dir / Path(n).name).write_bytes(zf.read(n))  # flatten: never trust archive paths
        return list(read_shapefile(work_dir / Path(member).name))


def fetch_hdx_cod_ab(sess: requests.Session, src: dict[str, Any], work_dir: Path) -> tuple[list[dict[str, Any]], str]:
    pkg = _get(sess, HDX_PACKAGE_API, params={"id": src["dataset"]}, timeout=60).json()["result"]
    fmt = str(src.get("format") or "SHP").upper()
    res = [r for r in pkg.get("resources", []) if str(r.get("format") or "").upper() == fmt]
    if not res:
        raise ValueError(f"{src['dataset']}: no {fmt} resource")
    url = res[0]["url"]
    content = _get(sess, url, timeout=600).content
    return _features_from_zip(content, src["layer"], work_dir), url


def fetch_arcgis_query(sess: requests.Session, src: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    feats: list[dict[str, Any]] = []
    offset = 0
    page = int(src.get("page_size", 200))
    while True:
        params = {
            "where": src.get("where", "1=1"),
            "outFields": "*",
            "outSR": 4326,
            "returnGeometry": "true",
            "f": "geojson",
            "resultOffset": offset,
            "resultRecordCount": page,
            **(src.get("params") or {}),
        }
        batch = _get(sess, src["url"], params=params, timeout=180).json()
        got = batch.get("features") or []
        feats.extend(got)
        if len(got) < page and not batch.get("exceededTransferLimit"):
            break
        offset += len(got)
        if not got:
            break
    return feats, src["url"]


def fetch_geojson_url(sess: requests.Session, src: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    return _get(sess, src["url"], params=src.get("params"), timeout=180).json().get("features") or [], src["url"]


def fetch_zip_url(sess: requests.Session, src: dict[str, Any], work_dir: Path) -> tuple[list[dict[str, Any]], str]:
    return _features_from_zip(_get(sess, src["url"], timeout=600).content, src["layer"], work_dir), src["url"]


def _clean(geom: dict[str, Any]) -> Any:
    g = shape(geom)
    return g if g.is_valid else make_valid(g)


def normalize_features(raw: list[dict[str, Any]], src: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep polygons, attach `name`/`names`/`country_code`, and dissolve when requested."""
    iso2 = str(src["iso2"]).upper()
    name_fields = list(src.get("name_fields") or ["name", "NAME"])
    exclude = re.compile(src["exclude_name_regex"], re.IGNORECASE) if src.get("exclude_name_regex") else None
    rows: list[tuple[str, list[str], dict[str, Any]]] = []
    for f in raw:
        geom = f.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        props = f.get("properties") or {}
        names = [str(props[k]).strip() for k in name_fields if props.get(k) not in (None, "") and str(props[k]).strip()]
        if names and exclude and any(exclude.search(n) for n in names):
            continue  # e.g. TIGER "County subdivision not defined" water polygons
        rows.append((names[0] if names else "", names, geom))

    if src.get("dissolve_name"):
        merged = unary_union([_clean(g) for _, _, g in rows])
        rows = [(src["dissolve_name"], [src["dissolve_name"]], mapping(merged))]
    elif src.get("dissolve_by"):
        key = src["dissolve_by"]
        groups: dict[str, list[Any]] = {}
        for f in raw:
            geom = f.get("geometry")
            if geom and geom.get("type") in ("Polygon", "MultiPolygon"):
                k = str((f.get("properties") or {}).get(key) or "").strip()
                if k:
                    groups.setdefault(k, []).append(_clean(geom))
        rows = [(k, [k], mapping(unary_union(gs))) for k, gs in groups.items()]

    by_name = {name: geom for name, _, geom in rows}
    for new_name, members in (src.get("extra_dissolves") or {}).items():
        missing = [m for m in members if m not in by_name]
        if missing:
            raise ValueError(f"{src['id']}: extra_dissolves {new_name!r} members not found: {missing}")
        rows.append((new_name, [new_name], mapping(unary_union([_clean(by_name[m]) for m in members]))))

    out = []
    for name, names, geom in rows:
        if not name:
            continue
        out.append({
            "type": "Feature",
            "properties": {"name": name, "names": names, "country_code": iso2},
            "geometry": geom,
        })
    return out


def run(sources: list[dict[str, Any]], out_dir: Path, *, only: set[str] | None, allowed_licenses: list[str] | None) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
    files: dict[str, Any] = dict(manifest.get("files") or {})
    sess = requests.Session()
    work_root = out_dir / "_work"
    for src in sources:
        sid = src["id"]
        if only and sid not in only:
            continue
        if src.get("enabled", True) is False:
            print(f"[SKIP] {sid}: disabled")
            continue
        lic = str(src.get("license") or "")
        if not is_permissive_gb_license(lic, allowed_licenses):
            print(f"[REFUSED] {sid}: license {lic!r} is not on the permissive allow-list")
            continue
        provider = src["provider"]
        try:
            if provider == "hdx_cod_ab":
                raw, url = fetch_hdx_cod_ab(sess, src, work_root / sid)
            elif provider == "arcgis_query":
                raw, url = fetch_arcgis_query(sess, src)
            elif provider == "geojson_url":
                raw, url = fetch_geojson_url(sess, src)
            elif provider == "zip_url":
                raw, url = fetch_zip_url(sess, src, work_root / sid)
            else:
                raise ValueError(f"unknown provider {provider!r}")
        except Exception as exc:
            print(f"[FAIL] {sid}: {exc}")
            continue
        feats = normalize_features(raw, src)
        fname = f"{str(src['iso2']).upper()}_{sid}.geojson"
        (out_dir / fname).write_text(json.dumps({"type": "FeatureCollection", "features": feats}, ensure_ascii=False), encoding="utf-8")
        files[fname] = {
            "id": sid,
            "source": sid,
            "license": lic,
            "attribution": src.get("attribution"),
            "url": url,
            "placetypes": src.get("placetypes") or ["region", "county"],
            "features": len(feats),
            "retrieved": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        print(f"[OK] {sid}: {len(feats)} features -> {fname} ({lic})")
    manifest = {"schema_version": 1, "files": files}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUT, help="Directory to pass to backfill_boundaries.py --local-backfill-dir")
    parser.add_argument("--only", nargs="*", help="Restrict to these source ids")
    parser.add_argument("--list", action="store_true", help="List configured sources and exit")
    args = parser.parse_args()

    cfg = load_etl_config(args.config)
    perm = (cfg.get("compliance") or {}).get("permissive_backfill") or {}
    sources = perm.get("local_sources") or []
    if args.list:
        for s in sources:
            print(f"{s['id']:<24} {s['iso2']}  {s['provider']:<13} {s.get('license')}")
        return
    run(sources, args.output, only=set(args.only) if args.only else None, allowed_licenses=perm.get("allowed_geoboundaries_licenses"))


if __name__ == "__main__":
    main()
