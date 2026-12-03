#!/usr/bin/env python3
"""Raw byte-level DBF + Shapefile reader handling truncated UTF-8 headers and mixed GBK values."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import struct
from typing import Iterator


# Known truncated UTF-8 DBF 11-byte field names (from china-village-boundaries CHANGELOG & metadata)
KNOWN_FIELD_BYTES: dict[bytes, str] = {
    # Shanghai 2nd set (recovered in CHANGELOG.md)
    bytes.fromhex("e68980e5b19ee8a197e9"): "所属街道",
    bytes.fromhex("e68980e5b19ee8a197ef"): "所属街道",
    bytes.fromhex("e68980e5b19ee58cbae5"): "所属区域",
    bytes.fromhex("e68980e5b19ee58cbaef"): "所属区域",
    bytes.fromhex("e5b185e5a794e4bc9ae4"): "居委会编码",
    bytes.fromhex("e5b185e5a794e4bc9ae5"): "居委会名称",
    bytes.fromhex("e68980e5b19ee5a4a7e5"): "所属大区",
    bytes.fromhex("e68980e5b19ee5a4a7ef"): "所属大区",
    bytes.fromhex("e68980e5b19ee58a9fe8"): "所属功能区",
    bytes.fromhex("e68980e5b19ee58a9fef"): "所属功能区",
    bytes.fromhex("e8a197e98193e4bba3e7"): "街道代码",
    bytes.fromhex("e8a197e98193e5908de7"): "街道名称",
    bytes.fromhex("e58e9fe8a197e98193e7"): "原街道名",
    bytes.fromhex("e58e9fe5b185e5a794e4"): "原居委会名",
    bytes.fromhex("e5b185e5a794e6a0b8e6"): "居委会核实",
    bytes.fromhex("e887aae5ae9ae4b989e7"): "自定义字段",
    bytes.fromhex("e7bd91e6a0bce5908de7"): "网格名称",
    bytes.fromhex("e7bd91e6a0bce7b1bbe5"): "网格类型",
    bytes.fromhex("e7bd91e6a0bce7bc96e7"): "网格编号",
    bytes.fromhex("e697a7e5b185e5a794e5"): "旧居委会名",
    bytes.fromhex("e8b4a3e4bbbde7bd91e6"): "责任网格管理",
    bytes.fromhex("e69d91e5b185e7b1bbe5"): "村居类型",
    # Guangdong 广东省CJ.shp truncated UTF-8 headers
    "省级区".encode("utf-8"): "省级区划",
    "市级区".encode("utf-8"): "市级区划",
    "区县级".encode("utf-8"): "区县级",
    "乡镇级".encode("utf-8"): "乡镇级",
    "乡镇街".encode("utf-8"): "乡镇街道",
    # Heilongjiang 森工管局 truncated UTF-8
    "森工管".encode("utf-8"): "森工管局",
    # Tianjin 是否农业/涉农
    "是否农".encode("utf-8"): "是否农业",
}

# Exact recovered names when metadata/dbf bytes were UTF-8 truncated at 10-11 bytes
KNOWN_HEX_PREFIXES: dict[str, str] = {
    "e68980e5b19ee8a197": "所属街道",
    "e68980e5b19ee58cba": "所属区域",
    "e5b185e5a794e4bc9ae4": "居委会编码",
    "e5b185e5a794e4bc9ae5": "居委会名称",
    "e68980e5b19ee5a4a7": "所属大区",
    "e68980e5b19ee58a9f": "所属功能区",
    "e8a197e98193e4bba3": "街道代码",
    "e8a197e98193e5908d": "街道名称",
    "e58e9fe8a197e98193": "原街道名",
    "e58e9fe5b185e5a794": "原居委会名",
    "e5b185e5a794e6a0b8": "居委会核实",
    "e887aae5ae9ae4b989": "自定义字段",
    "e7bd91e6a0bce5908d": "网格名称",
    "e7bd91e6a0bce7b1bb": "网格类型",
    "e7bd91e6a0bce7bc96": "网格编号",
    "e697a7e5b185e5a794": "旧居委会名",
    "e8b4a3e4bbbde7bd91": "责任网格管理",
    "e69d91e5b185e7b1bb": "村居类型",
    "e79c81e7baa7e58cba": "省级区划",
    "e79c81e7baa7e5908d": "省级名称",
    "e5b882e7baa7e58cba": "市级区划",
    "e5b882e7baa7e5908d": "市级名称",
    "e58cbae58ebfe7baa7": "区县级区",
    "e58cbae58ebfe5908d": "区县名称",
    "e4b9a1e99587e7baa7": "乡镇级",
    "e4b9a1e99587e8a197": "乡镇街道",
    "e6a3aee5b7a5e7aea1": "森工管局",
    "e698afe590a6e5869c": "是否涉农",
}


@dataclass
class DbfField:
    name: str
    raw_name_hex: str
    field_type: str
    length: int
    decimal_count: int
    truncated_or_repaired: bool = False


@dataclass
class DbfReadStats:
    total_records: int = 0
    deleted_records: int = 0
    utf8_values: int = 0
    gbk_fallback_values: int = 0
    replacement_char_records: int = 0
    truncated_header_fields: list[str] = field(default_factory=list)


def _decode_dbf_field_name(raw_bytes: bytes) -> tuple[str, bool]:
    """Decode raw 11-byte DBF field name, recovering truncated UTF-8 or GBK sequences."""
    trimmed = raw_bytes.split(b"\x00", 1)[0]
    if not trimmed:
        return "UNKNOWN", True

    if trimmed in KNOWN_FIELD_BYTES:
        return KNOWN_FIELD_BYTES[trimmed], True

    hex_str = trimmed.hex()
    for prefix, mapped in KNOWN_HEX_PREFIXES.items():
        if hex_str.startswith(prefix):
            return mapped, True

    # Try exact UTF-8 first
    try:
        decoded = trimmed.decode("utf-8", errors="strict")
        if "\ufffd" not in decoded:
            return decoded, False
    except UnicodeDecodeError:
        pass

    # If UTF-8 failed at trailing incomplete multi-byte char, strip up to 3 trailing bytes
    for drop in (1, 2, 3):
        if len(trimmed) > drop:
            try:
                decoded = trimmed[:-drop].decode("utf-8", errors="strict")
                if "\ufffd" not in decoded and decoded:
                    return decoded, True
            except UnicodeDecodeError:
                pass

    # Try GB18030 (in case header itself was GBK-encoded)
    try:
        decoded = trimmed.decode("gb18030", errors="strict")
        return decoded, True
    except UnicodeDecodeError:
        pass

    for drop in (1, 2):
        if len(trimmed) > drop:
            try:
                decoded = trimmed[:-drop].decode("gb18030", errors="strict")
                if decoded:
                    return decoded, True
            except UnicodeDecodeError:
                pass

    return f"_hex_{hex_str}", True


def _dedup_field_names(fields: list[DbfField]) -> None:
    seen: dict[str, int] = {}
    for f in fields:
        base = f.name
        if base in seen:
            seen[base] += 1
            f.name = f"{base}__{seen[base]}"
        else:
            seen[base] = 0


def read_dbf_header(dbf_path: Path) -> tuple[int, int, int, list[DbfField]]:
    """Parse binary DBF header and return (num_records, header_len, record_len, fields)."""
    with dbf_path.open("rb") as fh:
        hdr = fh.read(32)
        if len(hdr) < 32:
            raise ValueError(f"Truncated DBF header: {dbf_path}")
        num_records = struct.unpack_from("<I", hdr, 4)[0]
        header_len = struct.unpack_from("<H", hdr, 8)[0]
        record_len = struct.unpack_from("<H", hdr, 10)[0]

        fields: list[DbfField] = []
        while fh.tell() < header_len:
            peek = fh.read(1)
            if not peek or peek == b"\r":
                break
            rest = fh.read(31)
            if len(rest) < 31:
                break
            desc = peek + rest
            raw_name = desc[:11]
            ftype = chr(desc[11])
            flen = desc[16]
            fdec = desc[17]
            name, repaired = _decode_dbf_field_name(raw_name)
            fields.append(
                DbfField(
                    name=name,
                    raw_name_hex=raw_name.split(b"\x00", 1)[0].hex(),
                    field_type=ftype,
                    length=flen,
                    decimal_count=fdec,
                    truncated_or_repaired=repaired,
                )
            )
    _dedup_field_names(fields)
    return num_records, header_len, record_len, fields


def _decode_value(raw: bytes, ftype: str, stats: DbfReadStats) -> tuple[object, bool]:
    """Decode single DBF cell bytes -> (value, has_replacement_char)."""
    if ftype == "C":
        cleaned = raw.rstrip(b" \x00")
        if not cleaned:
            return "", False
        if b"\xef\xbf\xbd" in cleaned:
            text = cleaned.decode("utf-8", errors="replace").strip()
            stats.utf8_values += 1
            return text, True
        try:
            text = cleaned.decode("utf-8", errors="strict").strip()
            stats.utf8_values += 1
            return text, False
        except UnicodeDecodeError:
            text = cleaned.decode("gb18030", errors="replace").strip()
            stats.gbk_fallback_values += 1
            return text, ("\ufffd" in text)
    elif ftype in ("N", "F"):
        s = raw.decode("ascii", errors="ignore").strip()
        if not s:
            return None, False
        try:
            if "." in s:
                return float(s), False
            return int(s), False
        except ValueError:
            return s, False
    elif ftype == "L":
        s = raw.decode("ascii", errors="ignore").strip().upper()
        if s in ("T", "Y", "1"):
            return True, False
        if s in ("F", "N", "0"):
            return False, False
        return None, False
    elif ftype == "D":
        return raw.decode("ascii", errors="ignore").strip(), False
    else:
        try:
            return raw.rstrip(b" \x00").decode("utf-8", errors="strict").strip(), False
        except UnicodeDecodeError:
            return raw.rstrip(b" \x00").decode("gb18030", errors="replace").strip(), False


def iter_shp_records(
    shp_path: Path, stats: DbfReadStats | None = None
) -> Iterator[tuple[int, dict, dict, bool]]:
    """Stream (row_index, attrs_dict, geojson_geom_dict, has_encoding_corruption) from SHP+DBF."""
    import shapefile

    if stats is None:
        stats = DbfReadStats()
    dbf_path = shp_path.with_suffix(".dbf")
    shx_path = shp_path.with_suffix(".shx")
    num_records, header_len, record_len, fields = read_dbf_header(dbf_path)
    for f in fields:
        if f.truncated_or_repaired:
            stats.truncated_header_fields.append(f"{f.raw_name_hex}->{f.name}")

    with (
        shp_path.open("rb") as shp_fh,
        shx_path.open("rb") as shx_fh,
        dbf_path.open("rb") as dbf_fh,
    ):
        sf = shapefile.Reader(shp=shp_fh, shx=shx_fh)
        dbf_fh.seek(header_len)
        shapes_iter = sf.iterShapes()
        for row_idx in range(num_records):
            rec_bytes = dbf_fh.read(record_len)
            if len(rec_bytes) < record_len:
                break
            shape_obj = next(shapes_iter, None)
            if shape_obj is None:
                break
            if rec_bytes[0:1] == b"*":
                stats.deleted_records += 1
                continue
            stats.total_records += 1
            attrs: dict = {}
            pos = 1
            row_corrupted = False
            for f in fields:
                cell = rec_bytes[pos : pos + f.length]
                pos += f.length
                val, bad = _decode_value(cell, f.field_type, stats)
                if bad:
                    row_corrupted = True
                attrs[f.name] = val
            if row_corrupted:
                stats.replacement_char_records += 1
            yield row_idx, attrs, shape_obj.__geo_interface__, row_corrupted
