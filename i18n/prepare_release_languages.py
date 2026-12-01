#!/usr/bin/env python3
"""Bind source-language names to exactly the administrative identities in a built FGB."""
import argparse
import json
from pathlib import Path
import sqlite3
import struct
import sys
import hashlib
from flatbuffers.table import Table
from flatbuffers.number_types import Uint64Flags, Uint16Flags
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from etl.stitcher import extract_direct_names
from geojson_stream import features as geojson_features
from i18n.i18n_builder import build_split_i18n_packs


def scalar(table, slot, flag, default=0):
    offset = table.Offset(slot)
    return table.Get(flag, table.Pos + offset) if offset else default

def _name_variants(text):
    norm = " ".join(str(text or "").strip().lower().split())
    if not norm:
        return []
    variants = [norm]
    for suffix in (
        " special administrative region",
        " autonomous region",
        " municipality",
        " province",
        " prefecture",
        " city",
        "特别行政区",
        "自治区",
        "省",
        "市",
    ):
        if norm.endswith(suffix) and len(norm) > len(suffix):
            trimmed = norm[: -len(suffix)].strip()
            if trimmed and trimmed not in variants:
                variants.append(trimmed)
    return variants


def metadata(path):
    p = Path(path)
    if p.suffix.lower() in (".geojson", ".json"):
        for feat in geojson_features(p):
            yield feat.get("properties") or {}
        return
    with p.open("rb") as stream:
        if stream.read(8)!=b"fgb\x03fgb\x00":raise ValueError("FGB v3 required")
        length=struct.unpack("<I",stream.read(4))[0];raw=stream.read(length)
        header=Table(raw,struct.unpack_from("<I",raw)[0])
        count=scalar(header,20,Uint64Flags);node=scalar(header,22,Uint16Flags,16)
        if node<2 or not count:raise ValueError("Indexed nonempty FGB required")
        size=count;level=count
        while True:
            level=(level+node-1)//node;size+=level
            if level==1:break
        stream.seek(size*40,1)
        for _ in range(count):
            length=struct.unpack("<I",stream.read(4))[0];raw=stream.read(length)
            if len(raw)!=length:raise ValueError("Truncated FGB")
            feature=Table(raw,struct.unpack_from("<I",raw)[0]);slot=feature.Offset(6)
            begin=feature.Vector(slot);length=feature.VectorLen(slot);values=raw[begin:begin+length]
            if values[:2]!=b"\x00\x00" or struct.unpack_from("<I",values,2)[0]!=len(values)-6:raise ValueError("Canonical FGB string properties required")
            yield json.loads(values[6:])
        if stream.read(1):raise ValueError("Trailing FGB bytes")

def prepare(data, raw_records, output):
    output=Path(output).resolve()
    if output.exists():raise FileExistsError(output)
    units={};features=0
    for props in metadata(data):
        features+=1
        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            unit=props.get(level)
            if unit:
                identity=unit["stable_id"]
                if identity in units and units[identity]!=unit:raise ValueError("Conflicting unit "+identity)
                units[identity]=unit
    needed={identity[4:] for identity in units if identity.startswith("wof_")}
    source_names = {}
    country_names = {}
    by_code = {}
    by_name = {}
    database = sqlite3.connect(f"file:{Path(raw_records).resolve().as_posix()}?mode=ro", uri=True)
    tables = {r[0] for r in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "originals" in tables:
        rows = database.execute(
            "SELECT id,kind,country,active,json_extract(CAST(raw AS TEXT),'$.properties') "
            "FROM originals WHERE selected=1 OR kind IN ('country','region','macrocounty','county') ORDER BY id"
        )
        iter_records = ((str(i), k, c, bool(a), json.loads(r)) for i, k, c, a, r in rows)
    elif "geojson" in tables:
        cols = {r[1] for r in database.execute("PRAGMA table_info(geojson)")}
        clause = " WHERE is_alt=0" if "is_alt" in cols else ""
        rows = database.execute(f"SELECT id, body FROM geojson{clause} ORDER BY id")

        def _from_wof(cur):
            for wid, body in cur:
                feat = json.loads(body)
                p = feat.get("properties") or {}
                pt = p.get("wof:placetype")
                if pt not in ("country", "dependency", "region", "macrocounty", "county"):
                    continue
                active = (
                    p.get("edtf:deprecated", "uuuu") == "uuuu"
                    and p.get("edtf:cessation", "uuuu") == "uuuu"
                    and p.get("mz:is_current", 1) != 0
                )
                yield str(p.get("wof:id") or wid), ("country" if pt == "dependency" else pt), p.get("iso:country"), active, p

        iter_records = _from_wof(rows)
    else:
        database.close()
        raise ValueError(f"Unsupported SQLite schema in {raw_records}: expected 'geojson' or 'originals' table")

    for identity, kind, country, active, props in iter_records:
        names = {k: v for k, v in extract_direct_names(props).items() if v and v != "Unknown"}
        concordances = props.get("wof:concordances", {})
        entry = (names, {"wd": concordances.get("wd:id"), "gn": concordances.get("gn:id")})
        if identity in needed:
            source_names["wof_" + identity] = entry
        if kind == "country" and active and country:
            country_names["COUNTRY_" + country] = entry
        if active and country:
            iso = str(country).upper().strip()
            for val in concordances.values():
                if val is not None:
                    by_code.setdefault((iso, str(val).strip()), entry)
            for cand in set(names.values()) | ({str(props["wof:name"])} if props.get("wof:name") else set()):
                for norm in _name_variants(cand):
                    by_name.setdefault((iso, norm), entry)
    database.close()

    for identity, unit in units.items():
        if identity in source_names:
            names, concordances = source_names[identity]
        elif identity in country_names:
            names, concordances = country_names[identity]
        else:
            iso = identity.split("_", 1)[0].upper()
            entry = by_code.get((iso, unit["code"]))
            if entry is None:
                for cand in (unit["name"].get("zh"), unit["name"].get("en"), unit["name"].get("local")):
                    for norm in _name_variants(cand):
                        entry = by_name.get((iso, norm))
                        if entry is not None:
                            break
                    if entry is not None:
                        break
            names, concordances = entry if entry is not None else ({}, {})
        names = names.copy()
        en_fallback = (unit.get("name") or {}).get("en")
        for lang_key, lang_val in (unit.get("name") or {}).items():
            if lang_key != "local" and lang_val and lang_val != "Unknown":
                if lang_key == "en" or lang_val != en_fallback:
                    names.setdefault(lang_key, lang_val)
        unit["names"] = names
        unit["concordances"] = concordances
    output.parent.mkdir(parents=True,exist_ok=True)
    input_path=output.with_name(output.name+"-names-input.geojson")
    if input_path.exists():raise FileExistsError(input_path)
    with input_path.open("x",encoding="utf-8") as stream:
        stream.write('{"type":"FeatureCollection","features":[')
        for i,props in enumerate(metadata(data)):
            for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
                if props.get(level):props[level]=units[props[level]["stable_id"]]
            main=units[props["stable_id"]]
            props["names"]=main["names"];props["concordances"]=main["concordances"]
            if i:stream.write(",")
            stream.write("\n"+json.dumps({"type":"Feature","properties":props,"geometry":None},ensure_ascii=False,separators=(",",":")))
        stream.write("]}")
    build_split_i18n_packs(ROOT,output,input_path)
    with Path(data).open("rb") as stream:
        digest=hashlib.file_digest(stream,"sha256").hexdigest()
    report={"dataset_sha256":digest,"features":features,"unique_units":len(units),"source_named_wof_units":len(source_names),"input":str(input_path),"geometry":"metadata-only language-generation input; not a geometry dataset","fgb_unchanged":True}
    (output/"dataset-binding.json").write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(report,ensure_ascii=False),flush=True)

if __name__=="__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    parser=argparse.ArgumentParser();parser.add_argument("--data",required=True);parser.add_argument("--raw-records",required=True);parser.add_argument("--output",required=True)
    args=parser.parse_args();prepare(args.data,args.raw_records,args.output)
