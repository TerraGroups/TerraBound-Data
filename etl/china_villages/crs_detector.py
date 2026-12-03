#!/usr/bin/env python3
"""Pseudo-WGS84 (GCJ-02 / BD-09) offset detection & coordinate correction against Tianditu."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Callable
from shapely.geometry import Point, shape
from shapely.ops import transform as shapely_transform, unary_union
from shapely.strtree import STRtree


PI = math.pi
X_PI = PI * 3000.0 / 180.0
EARTH_A = 6378245.0
EARTH_EE = 0.006693421622965943


def is_out_of_china(lon: float, lat: float) -> bool:
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _transform_lat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * PI) + 40.0 * math.sin(y / 3.0 * PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * PI) + 320.0 * math.sin(y * PI / 30.0)) * 2.0 / 3.0
    return ret


def _transform_lon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * PI) + 20.0 * math.sin(2.0 * x * PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * PI) + 40.0 * math.sin(x / 3.0 * PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * PI) + 300.0 * math.sin(x / 30.0 * PI)) * 2.0 / 3.0
    return ret


def _delta(lon: float, lat: float) -> tuple[float, float]:
    d_lat = _transform_lat(lon - 105.0, lat - 35.0)
    d_lon = _transform_lon(lon - 105.0, lat - 35.0)
    rad_lat = lat / 180.0 * PI
    magic = math.sin(rad_lat)
    magic = 1.0 - EARTH_EE * magic * magic
    sqrt_magic = math.sqrt(magic)
    d_lat = (d_lat * 180.0) / ((EARTH_A * (1.0 - EARTH_EE)) / (magic * sqrt_magic) * PI)
    d_lon = (d_lon * 180.0) / (EARTH_A / sqrt_magic * math.cos(rad_lat) * PI)
    return d_lon, d_lat


def wgs84_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    if is_out_of_china(lon, lat):
        return lon, lat
    d_lon, d_lat = _delta(lon, lat)
    return lon + d_lon, lat + d_lat


def gcj02_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    if is_out_of_china(lon, lat):
        return lon, lat
    wgs_lon, wgs_lat = lon, lat
    for _ in range(6):
        d_lon, d_lat = _delta(wgs_lon, wgs_lat)
        diff_lon = (wgs_lon + d_lon) - lon
        diff_lat = (wgs_lat + d_lat) - lat
        if abs(diff_lon) < 1e-9 and abs(diff_lat) < 1e-9:
            break
        wgs_lon -= diff_lon
        wgs_lat -= diff_lat
    return wgs_lon, wgs_lat


def bd09_to_gcj02(lon: float, lat: float) -> tuple[float, float]:
    x = lon - 0.0065
    y = lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * X_PI)
    return z * math.cos(theta), z * math.sin(theta)


def bd09_to_wgs84(lon: float, lat: float) -> tuple[float, float]:
    glon, glat = bd09_to_gcj02(lon, lat)
    return gcj02_to_wgs84(glon, glat)


TRANSFORMS: dict[str, Callable[[float, float], tuple[float, float]]] = {
    "identity": lambda x, y: (x, y),
    "gcj02_to_wgs84": gcj02_to_wgs84,
    "bd09_to_wgs84": bd09_to_wgs84,
    "wgs84_to_gcj02": wgs84_to_gcj02,
}


def apply_transform_to_geom(geom, fn_name: str):
    if fn_name == "identity":
        return geom
    fn = TRANSFORMS[fn_name]

    def _vec(xs, ys, zs=None):
        out_x = []
        out_y = []
        for x, y in zip(xs, ys):
            nx, ny = fn(x, y)
            out_x.append(nx)
            out_y.append(ny)
        return (out_x, out_y) if zs is None else (out_x, out_y, zs)

    return shapely_transform(_vec, geom)


def approx_deg_to_meters(deg_dist: float, lat: float) -> float:
    return deg_dist * 111_320.0 * max(0.2, math.cos(math.radians(lat)))


@dataclass
class CrsDetectionReport:
    status: str  # WGS84_VERIFIED | PSEUDO_WGS84_GCJ02 | PSEUDO_WGS84_BD09 | OVER_SHIFTED_DEGCJ | PROJECTED_NON_WGS84 | INSUFFICIENT_REF
    recommended_transform: str
    sampled_vertices: int
    median_errors_m: dict[str, float]
    mean_errors_m: dict[str, float]


def _extract_exterior_coords(geom, max_pts: int) -> list[tuple[float, float]]:
    coords: list[tuple[float, float]] = []
    if geom.is_empty:
        return coords
    if geom.geom_type == "Polygon":
        pts = list(geom.exterior.coords)
        step = max(1, len(pts) // max(1, max_pts))
        coords.extend((p[0], p[1]) for p in pts[::step][:max_pts])
    elif hasattr(geom, "geoms"):
        per_part = max(5, max_pts // max(1, len(geom.geoms)))
        for g in geom.geoms:
            coords.extend(_extract_exterior_coords(g, per_part))
            if len(coords) >= max_pts:
                break
    elif geom.geom_type in ("LineString", "LinearRing"):
        pts = list(geom.coords)
        step = max(1, len(pts) // max(1, max_pts))
        coords.extend((p[0], p[1]) for p in pts[::step][:max_pts])
    return coords[:max_pts]


def detect_crs_offset(
    sample_geoms_by_county: dict[str, list],
    tianditu_counties: dict[str, object],
    tianditu_prov_geom,
) -> CrsDetectionReport:
    """
    Detect whether input geometry uses true WGS84 or pseudo-WGS84 (GCJ-02 / BD-09).
    Dissolves up to 4 sample counties' villages (or border villages) and compares
    their outer perimeter against authoritative Tianditu boundaries.
    """
    test_points: list[tuple[float, float]] = []
    ref_lines: list = []

    # Check bounds first
    for geoms in sample_geoms_by_county.values():
        for g in geoms[:20]:
            minx, miny, maxx, maxy = g.bounds
            if abs(minx) > 180 or abs(maxx) > 180 or abs(miny) > 90 or abs(maxy) > 90:
                return CrsDetectionReport(
                    status="PROJECTED_NON_WGS84",
                    recommended_transform="identity",
                    sampled_vertices=0,
                    median_errors_m={},
                    mean_errors_m={},
                )

    # Prefer dissolving 2-4 matched counties with moderate record counts (50..800 records)
    matched_counties = [
        (c, geoms)
        for c, geoms in sample_geoms_by_county.items()
        if c in tianditu_counties and 20 <= len(geoms) <= 1200
    ]
    matched_counties.sort(key=lambda kv: abs(len(kv[1]) - 250))

    if matched_counties:
        for county_code, geoms in matched_counties[:4]:
            try:
                dissolved = unary_union([g if g.is_valid else g.buffer(0) for g in geoms])
                pts = _extract_exterior_coords(dissolved.boundary, 350)
                test_points.extend(pts)
                ref_lines.append(tianditu_counties[county_code].boundary)
            except Exception:
                continue

    # Fallback: compare villages near Tianditu province exterior boundary
    if len(test_points) < 30 and tianditu_prov_geom is not None:
        prov_boundary = tianditu_prov_geom.boundary
        prov_buf = prov_boundary.buffer(0.015)
        border_geoms = []
        for geoms in sample_geoms_by_county.values():
            for g in geoms:
                if g.intersects(prov_buf):
                    border_geoms.append(g if g.is_valid else g.buffer(0))
                if len(border_geoms) >= 600:
                    break
            if len(border_geoms) >= 600:
                break
        if border_geoms:
            try:
                dissolved = unary_union(border_geoms)
                # Keep only boundary segments near the province border
                for pt in _extract_exterior_coords(dissolved.boundary, 1200):
                    if prov_buf.contains(Point(pt)):
                        test_points.append(pt)
                ref_lines.append(prov_boundary)
            except Exception:
                pass

    if len(test_points) < 15 or not ref_lines:
        return CrsDetectionReport(
            status="INSUFFICIENT_REF",
            recommended_transform="identity",
            sampled_vertices=len(test_points),
            median_errors_m={},
            mean_errors_m={},
        )

    ref_union = unary_union(ref_lines)
    median_errors: dict[str, float] = {}
    mean_errors: dict[str, float] = {}

    for name, fn in TRANSFORMS.items():
        dists_m: list[float] = []
        for lon, lat in test_points:
            tx, ty = fn(lon, lat)
            d_deg = Point(tx, ty).distance(ref_union)
            dists_m.append(approx_deg_to_meters(d_deg, ty))
        dists_m.sort()
        n = len(dists_m)
        median_errors[name] = round(dists_m[n // 2], 1)
        mean_errors[name] = round(sum(dists_m) / n, 1)

    id_med = median_errors["identity"]
    best_name = min(median_errors, key=lambda k: median_errors[k])
    best_med = median_errors[best_name]

    status = "WGS84_VERIFIED"
    chosen = "identity"
    if best_name != "identity" and (id_med - best_med) >= 150.0 and best_med <= 250.0:
        chosen = best_name
        if best_name == "gcj02_to_wgs84":
            status = "PSEUDO_WGS84_GCJ02"
        elif best_name == "bd09_to_wgs84":
            status = "PSEUDO_WGS84_BD09"
        elif best_name == "wgs84_to_gcj02":
            status = "OVER_SHIFTED_DEGCJ"

    return CrsDetectionReport(
        status=status,
        recommended_transform=chosen,
        sampled_vertices=len(test_points),
        median_errors_m=median_errors,
        mean_errors_m=mean_errors,
    )
