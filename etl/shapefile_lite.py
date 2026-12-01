#!/usr/bin/env python3
"""
Minimal, dependency-free ESRI Shapefile polygon reader returning WGS-84 GeoJSON features.

Scope (deliberately small; used by `fetch_permissive_boundaries.py`):
  - `.shp` shape types Polygon (5), PolygonZ (15), PolygonM (25); null shapes are skipped.
  - `.dbf` attribute tables (character, numeric, float, date, logical), decoded via `.cpg` or UTF-8.
  - `.prj` coordinate systems: geographic WGS-84 / RGPF / ITRF-aligned datums (pass-through),
    WGS-84 Web Mercator (EPSG:3857 family), and Transverse Mercator / UTM on the WGS-84/GRS80
    ellipsoid. Any other projection raises `ValueError` instead of guessing.

Shapefile rings are clockwise for outer boundaries and counter-clockwise for holes; holes are
attached to the smallest outer ring that contains them.
"""
from __future__ import annotations

import math
from pathlib import Path
import re
import struct
from typing import Any, Callable, Iterator

from shapely.geometry import Point, Polygon

_WGS84_A = 6378137.0
_WGS84_F = 1 / 298.257223563
_GEOGRAPHIC_DATUMS = ("WGS_1984", "WGS84", "WGS 84", "RGPF", "ITRF", "GRS_1980", "GRS 1980", "RGNC", "NAD_1983", "NAD83")


def _prj_params(prj: str) -> dict[str, float]:
    return {k.lower(): float(v) for k, v in re.findall(r'PARAMETER\["([^"]+)",\s*([-0-9.eE+]+)\]', prj)}


def _web_mercator_inverse(x: float, y: float) -> tuple[float, float]:
    lon = math.degrees(x / _WGS84_A)
    lat = math.degrees(2 * math.atan(math.exp(y / _WGS84_A)) - math.pi / 2)
    return lon, lat


def _transverse_mercator_inverse(lon0: float, k0: float, fe: float, fn: float, lat0: float = 0.0) -> Callable[[float, float], tuple[float, float]]:
    """USGS (Snyder 1987) inverse Transverse Mercator on the WGS-84 ellipsoid."""
    a, f = _WGS84_A, _WGS84_F
    e2 = f * (2 - f)
    ep2 = e2 / (1 - e2)
    e1 = (1 - math.sqrt(1 - e2)) / (1 + math.sqrt(1 - e2))

    def meridian_arc(phi: float) -> float:
        return a * (
            (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256) * phi
            - (3 * e2 / 8 + 3 * e2**2 / 32 + 45 * e2**3 / 1024) * math.sin(2 * phi)
            + (15 * e2**2 / 256 + 45 * e2**3 / 1024) * math.sin(4 * phi)
            - (35 * e2**3 / 3072) * math.sin(6 * phi)
        )

    m0 = meridian_arc(math.radians(lat0))
    lam0 = math.radians(lon0)

    def inv(x: float, y: float) -> tuple[float, float]:
        m = m0 + (y - fn) / k0
        mu = m / (a * (1 - e2 / 4 - 3 * e2**2 / 64 - 5 * e2**3 / 256))
        phi1 = (
            mu
            + (3 * e1 / 2 - 27 * e1**3 / 32) * math.sin(2 * mu)
            + (21 * e1**2 / 16 - 55 * e1**4 / 32) * math.sin(4 * mu)
            + (151 * e1**3 / 96) * math.sin(6 * mu)
            + (1097 * e1**4 / 512) * math.sin(8 * mu)
        )
        sin1, cos1, tan1 = math.sin(phi1), math.cos(phi1), math.tan(phi1)
        c1 = ep2 * cos1**2
        t1 = tan1**2
        n1 = a / math.sqrt(1 - e2 * sin1**2)
        r1 = a * (1 - e2) / (1 - e2 * sin1**2) ** 1.5
        d = (x - fe) / (n1 * k0)
        lat = phi1 - (n1 * tan1 / r1) * (
            d**2 / 2
            - (5 + 3 * t1 + 10 * c1 - 4 * c1**2 - 9 * ep2) * d**4 / 24
            + (61 + 90 * t1 + 298 * c1 + 45 * t1**2 - 252 * ep2 - 3 * c1**2) * d**6 / 720
        )
        lon = lam0 + (
            d
            - (1 + 2 * t1 + c1) * d**3 / 6
            + (5 - 2 * c1 + 28 * t1 - 3 * c1**2 + 8 * ep2 + 24 * t1**2) * d**5 / 120
        ) / cos1
        return math.degrees(lon), math.degrees(lat)

    return inv


def transformer_from_prj(prj: str | None) -> Callable[[float, float], tuple[float, float]] | None:
    """Return an (x, y) -> (lon, lat) function, or None for geographic coordinates already in degrees."""
    if not prj or not prj.strip():
        return None  # Shapefiles without .prj in COD-AB / TIGER exports are geographic WGS-84
    text = prj.strip()
    up = text.upper()
    if not up.startswith("PROJCS"):
        if up.startswith("GEOGCS") and any(d.upper() in up for d in _GEOGRAPHIC_DATUMS):
            return None
        raise ValueError(f"Unsupported geographic CRS in .prj: {text[:120]}")
    if not any(d.upper() in up for d in _GEOGRAPHIC_DATUMS):
        raise ValueError(f"Unsupported datum in .prj: {text[:120]}")
    params = _prj_params(text)
    if "MERCATOR_AUXILIARY_SPHERE" in up or "WEB_MERCATOR" in up or "PSEUDO" in up and "MERCATOR" in up:
        return _web_mercator_inverse
    if "TRANSVERSE_MERCATOR" in up or "UTM" in up:
        lon0 = params.get("central_meridian")
        k0 = params.get("scale_factor", 0.9996)
        fe = params.get("false_easting", 500000.0)
        fn = params.get("false_northing", 0.0)
        lat0 = params.get("latitude_of_origin", 0.0)
        if lon0 is None:
            zone = re.search(r"UTM[_ ]ZONE[_ ](\d+)([NS])", up)
            if not zone:
                raise ValueError(f"Cannot determine UTM zone from .prj: {text[:120]}")
            lon0 = -183 + 6 * int(zone.group(1))
            fn = 10000000.0 if zone.group(2) == "S" else 0.0
        return _transverse_mercator_inverse(lon0, k0, fe, fn, lat0)
    raise ValueError(f"Unsupported projection in .prj: {text[:120]}")


def _read_dbf(path: Path, encoding: str) -> list[dict[str, Any]]:
    data = path.read_bytes()
    num_records, header_len, record_len = struct.unpack("<IHH", data[4:12])
    fields = []
    pos = 32
    while data[pos] != 0x0D:
        name = data[pos:pos + 11].split(b"\x00", 1)[0].decode("ascii", "replace")
        ftype = chr(data[pos + 11])
        flen = data[pos + 16]
        fields.append((name, ftype, flen))
        pos += 32
    rows = []
    for i in range(num_records):
        off = header_len + i * record_len
        rec = data[off:off + record_len]
        if not rec or rec[0:1] == b"*":
            rows.append({})
            continue
        row: dict[str, Any] = {}
        p = 1
        for name, ftype, flen in fields:
            raw = rec[p:p + flen]
            p += flen
            txt = raw.decode(encoding, "replace").strip()
            if ftype in ("N", "F"):
                try:
                    row[name] = float(txt) if txt and ("." in txt or "e" in txt.lower()) else (int(txt) if txt else None)
                except ValueError:
                    row[name] = None
            elif ftype == "L":
                row[name] = txt.upper() in ("Y", "T") if txt and txt not in ("?",) else None
            else:
                row[name] = txt
        rows.append(row)
    return rows


def _signed_area(ring: list[tuple[float, float]]) -> float:
    return 0.5 * sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(ring, ring[1:]))


def _assemble(rings: list[list[tuple[float, float]]]) -> dict[str, Any] | None:
    outers: list[list[tuple[float, float]]] = []
    holes: list[list[tuple[float, float]]] = []
    for r in rings:
        if len(r) < 4:
            continue
        (outers if _signed_area(r) <= 0 else holes).append(r)  # clockwise (negative area) = outer
    if not outers and holes:
        outers, holes = [list(reversed(h)) for h in holes], []
    polys: list[list[list[tuple[float, float]]]] = [[o] for o in outers]
    shapes = [Polygon(o) for o in outers]
    for h in holes:
        probe = Point(h[0])
        owners = [i for i, s in enumerate(shapes) if s.is_valid and s.contains(probe)]
        if owners:
            best = min(owners, key=lambda i: shapes[i].area)
            polys[best].append(h)
        else:
            polys.append([list(reversed(h))])
    if not polys:
        return None
    coords = [[[list(pt) for pt in ring] for ring in poly] for poly in polys]
    if len(coords) == 1:
        return {"type": "Polygon", "coordinates": coords[0]}
    return {"type": "MultiPolygon", "coordinates": coords}


def read_shapefile(shp_path: Path | str) -> Iterator[dict[str, Any]]:
    """Yield GeoJSON Features (WGS-84 lon/lat) from a polygon shapefile and its .dbf/.prj/.cpg siblings."""
    shp = Path(shp_path)
    stem = shp.with_suffix("")

    def sibling(ext: str) -> Path | None:
        for cand in (Path(str(stem) + ext), Path(str(stem) + ext.upper())):
            if cand.is_file():
                return cand
        return None

    prj_p, cpg_p, dbf_p = sibling(".prj"), sibling(".cpg"), sibling(".dbf")
    transform = transformer_from_prj(prj_p.read_text(encoding="utf-8", errors="replace") if prj_p else None)
    encoding = "utf-8"
    if cpg_p:
        cp = cpg_p.read_text(encoding="ascii", errors="replace").strip().lower()
        encoding = {"utf8": "utf-8", "utf-8": "utf-8", "1252": "cp1252", "ansi 1252": "cp1252", "iso-8859-1": "latin-1", "88591": "latin-1"}.get(cp, cp or "utf-8")
    attrs = _read_dbf(dbf_p, encoding) if dbf_p else []

    data = shp.read_bytes()
    pos = 100
    idx = 0
    while pos + 8 <= len(data):
        _rec_no, content_words = struct.unpack(">ii", data[pos:pos + 8])
        content = data[pos + 8:pos + 8 + content_words * 2]
        pos += 8 + content_words * 2
        props = attrs[idx] if idx < len(attrs) else {}
        idx += 1
        if len(content) < 4:
            continue
        stype = struct.unpack("<i", content[:4])[0]
        if stype == 0:
            continue
        if stype not in (5, 15, 25):
            raise ValueError(f"Unsupported shape type {stype} in {shp.name} (polygons only)")
        num_parts, num_points = struct.unpack("<ii", content[36:44])
        parts = list(struct.unpack(f"<{num_parts}i", content[44:44 + 4 * num_parts]))
        pts_off = 44 + 4 * num_parts
        flat = struct.unpack(f"<{2 * num_points}d", content[pts_off:pts_off + 16 * num_points])
        pts = list(zip(flat[0::2], flat[1::2]))
        if transform is not None:
            pts = [transform(x, y) for x, y in pts]
        bounds = parts + [num_points]
        rings = [pts[bounds[i]:bounds[i + 1]] for i in range(num_parts)]
        geom = _assemble(rings)
        if geom is None:
            continue
        yield {"type": "Feature", "properties": props, "geometry": geom}
