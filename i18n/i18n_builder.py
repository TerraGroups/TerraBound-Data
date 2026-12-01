#!/usr/bin/env python3
"""
TerraBound Global i18n Language Pack Generator:
Generates per-language dictionary files from GeoJSON + authority concordances
according to i18n/config.json.

Resolution Priority for EVERY (entity, target_lang):
  1. Explicit `overrides` in `i18n/config.json` (by `stable_id`)
  2. Configured `source_priority` (defaults to `default_source_priority` in `config.json`:
     `cldr` -> `wikidata` -> `wikipedia` -> `wikidata_sitelink` -> `geonames` ->
     `dr5hn` -> `osm` -> `wof` -> `web_evidence` -> `transliteration`)
  3. English fallback (`source = "english_fallback"`, `language = "en"`)
  4. Local official name fallback (`source = "local_fallback"`, `language = "local"`)
"""

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from geojson_stream import features as geojson_features

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def resolve_i18n_switches(
    data: dict,
    enable_osm: bool | None = None,
    enable_dr5hn: bool | None = None,
) -> dict[str, bool]:
    raw = (data or {}).get("source_switches") or {}
    return {
        "osm": bool(raw.get("osm", False)) if enable_osm is None else bool(enable_osm),
        "dr5hn": bool(raw.get("dr5hn", False)) if enable_dr5hn is None else bool(enable_dr5hn),
    }


def load_i18n_config(
    config_path: Path | None = None,
    *,
    enable_osm: bool | None = None,
    enable_dr5hn: bool | None = None,
) -> tuple[list[str], dict, dict[str, dict]]:
    path = Path(config_path) if config_path else DEFAULT_CONFIG
    data = json.loads(path.read_text(encoding="utf-8"))
    switches = resolve_i18n_switches(data, enable_osm=enable_osm, enable_dr5hn=enable_dr5hn)
    disabled = {src for src, on in switches.items() if not on}
    default_priority = [
        s
        for s in data.get("default_source_priority", ["cldr", "wof", "geonames", "wikidata"])
        if s not in disabled
    ]
    languages = []
    lang_rules: dict[str, dict] = {}
    for item in data.get("languages", []):
        if isinstance(item, dict):
            code = item["code"]
            languages.append(code)
            script_pat = item.get("script_regex")
            raw_prio = list(item.get("source_priority", default_priority))
            lang_rules[code] = {
                "require_non_ascii": bool(item.get("require_non_ascii", False)),
                "script_regex": re.compile(script_pat) if script_pat else None,
                "source_priority": [s for s in raw_prio if s not in disabled],
                "source_switches": switches,
            }
        else:
            code = str(item)
            languages.append(code)
            lang_rules[code] = {
                "require_non_ascii": False,
                "script_regex": None,
                "source_priority": list(default_priority),
                "source_switches": switches,
            }
    if not languages:
        raise ValueError(f"i18n config must define non-empty languages list: {path}")
    overrides = data.get("overrides", {})
    return languages, overrides, lang_rules


def _extract_authority_entry(entry: object) -> tuple[str, str] | None:
    if isinstance(entry, dict):
        val = str(entry.get("value", "")).strip()
        src = str(entry.get("source", "")).strip()
        if val:
            return val, (src or "wikidata")
    elif isinstance(entry, str) and entry.strip():
        return entry.strip(), "authority"
    return None


_LATIN_LANGS = {"en", "fr", "es", "de"}
_RE_LATIN_ALPHA = re.compile(r"[A-Za-z]")
_RE_NON_LATIN_SCRIPTS = re.compile(
    r"[\u0400-\u052f\u0530-\u058f\u0590-\u06ff\u0700-\u07bf\u0900-\u109f"
    r"\u10a0-\u10ff\u1200-\u137f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"
)


def _is_acceptable_value(
    val: str, require_non_ascii: bool, script_re=None, target_lang: str | None = None
) -> bool:
    s = str(val or "").strip()
    if not s or s == "Unknown":
        return False
    if target_lang in _LATIN_LANGS and (_RE_NON_LATIN_SCRIPTS.search(s) or not _RE_LATIN_ALPHA.search(s)):
        return False
    if require_non_ascii and s.isascii():
        return False
    if script_re is not None and not script_re.search(s):
        return False
    return True


def collect_source_candidates(
    entity_names: dict,
    conc: dict,
    target_lang: str,
    external_dict: dict,
    osm_dict: dict | None = None,
    identity: str | None = None,
    iso_code: str | None = None,
    require_non_ascii: bool = False,
    script_re=None,
    trans_dict: dict | None = None,
) -> dict[str, str]:
    """Collect valid candidate translations per source kind for cross-verification."""
    candidates: dict[str, str] = {}

    if identity and identity in external_dict:
        found = _extract_authority_entry(external_dict[identity].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            val, src = found
            candidates["cldr" if src in ("authority", "cldr") else src] = val

    if iso_code and f"ISO:{iso_code}" in external_dict and "cldr" not in candidates:
        found = _extract_authority_entry(external_dict[f"ISO:{iso_code}"].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            candidates["cldr"] = found[0]

    wd_id = conc.get("wd")
    if wd_id and str(wd_id) in external_dict:
        found = _extract_authority_entry(external_dict[str(wd_id)].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            val, src = found
            if src == "wikidata_sitelink":
                candidates["wikidata_sitelink"] = val
            else:
                candidates["wikidata" if src == "authority" else src] = val

    gn_id = conc.get("gn")
    if gn_id is not None and str(gn_id) in external_dict:
        found = _extract_authority_entry(external_dict[str(gn_id)].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            val, src = found
            candidates["geonames" if src == "authority" else src] = val

    if osm_dict and identity and identity in osm_dict:
        found = _extract_authority_entry(osm_dict[identity].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            candidates["osm"] = found[0]

    direct = entity_names.get(target_lang)
    if isinstance(direct, str) and _is_acceptable_value(direct, require_non_ascii, script_re, target_lang):
        candidates["wof"] = direct.strip()

    if trans_dict and identity and identity in trans_dict:
        found = _extract_authority_entry(trans_dict[identity].get(target_lang))
        if found and _is_acceptable_value(found[0], require_non_ascii, script_re, target_lang):
            candidates["transliteration"] = found[0]

    return candidates


def resolve_entity_name(
    entity_names: dict,
    conc: dict,
    target_lang: str,
    fallback_en: str,
    fallback_local: str,
    external_dict: dict,
    identity: str | None = None,
    source_priority: list[str] | None = None,
    require_non_ascii: bool = False,
    script_re=None,
    osm_dict: dict | None = None,
    iso_code: str | None = None,
    trans_dict: dict | None = None,
) -> tuple[str, str, str]:
    """
    Returns (resolved_name, actual_language, source).
    Checks sources in `source_priority` order,
    then falls back to English and finally local official name.
    """
    priority = source_priority or [
        "cldr",
        "wikidata",
        "wikipedia",
        "wikidata_sitelink",
        "geonames",
        "dr5hn",
        "osm",
        "wof",
        "web_evidence",
        "transliteration",
    ]
    candidates = collect_source_candidates(
        entity_names,
        conc,
        target_lang,
        external_dict,
        osm_dict=osm_dict,
        identity=identity,
        iso_code=iso_code,
        require_non_ascii=require_non_ascii,
        script_re=script_re,
        trans_dict=trans_dict,
    )

    for src_kind in priority:
        if src_kind in candidates:
            return candidates[src_kind], target_lang, src_kind

    if fallback_en and fallback_en.strip():
        if target_lang == "en":
            return fallback_en.strip(), "en", "wof"
        return fallback_en.strip(), "en", "english_fallback"

    if fallback_local and fallback_local.strip():
        return fallback_local.strip(), "local", "local_fallback"

    return "Unknown", "en", "english_fallback"


def build_split_i18n_packs(
    base_dir,
    output_dir=None,
    input_path=None,
    config_path=None,
    concordances_path=None,
    enrichment_path=None,
    evidence_path=None,
    osm_path=None,
    transliterations_path=None,
    *,
    enable_osm: bool | None = None,
    enable_dr5hn: bool | None = None,
):
    """Publish a new dictionary directory; never update a live directory file by file."""
    root = Path(base_dir)
    output = Path(output_dir or root / "data/i18n")
    if output.exists():
        raise FileExistsError(f"Use a new immutable output directory: {output}")

    languages, overrides, lang_rules = load_i18n_config(
        config_path, enable_osm=enable_osm, enable_dr5hn=enable_dr5hn
    )
    first_switches = next(iter(lang_rules.values()), {}).get("source_switches", {"osm": False, "dr5hn": False})
    osm_enabled = bool(first_switches.get("osm", False))
    external = Path(concordances_path) if concordances_path else root / "data/i18n_work/concordances_i18n.json"
    external_db = json.loads(external.read_text(encoding="utf-8")) if external.exists() else {}
    ev_file = Path(evidence_path) if evidence_path else root / "data/i18n_work/evidence_translations.json"
    if ev_file.exists():
        evidence_db = json.loads(ev_file.read_text(encoding="utf-8"))
        for sid, langs in evidence_db.items():
            if isinstance(langs, dict):
                external_db.setdefault(sid, {}).update(langs)
    osm_file = Path(osm_path) if osm_path else root / "data/i18n_work/osm_i18n.json"
    osm_db = json.loads(osm_file.read_text(encoding="utf-8")) if (osm_enabled and osm_file.exists()) else {}
    trans_file = Path(transliterations_path) if transliterations_path else root / "data/i18n_work/transliterations_i18n.json"
    trans_db = json.loads(trans_file.read_text(encoding="utf-8")) if trans_file.exists() else {}
    enrich_file = Path(enrichment_path) if enrichment_path else root / "data/i18n_work/concordance_enrichment.json"
    enrichment_db = json.loads(enrich_file.read_text(encoding="utf-8")) if enrich_file.exists() else {}

    entities = {}
    entity_meta = {}
    entity_level = {}
    hierarchies = []
    seen_hierarchies = set()
    source_geojson = Path(input_path) if input_path else root / "data/stitched_global_l2.geojson"
    for feature in geojson_features(source_geojson):
        props = feature["properties"]
        if props.get("schema_version") != 1:
            raise ValueError("Language packs require canonical Schema 1 features")
        path_tuple = tuple(
            (props.get(level) or {}).get("stable_id")
            for level in ("adm0", "adm1", "adm2", "adm3", "adm4")
        )
        if path_tuple not in seen_hierarchies:
            seen_hierarchies.add(path_tuple)
            hierarchies.append(path_tuple)
        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            current = props.get(level)
            if not current:
                continue
            identity = current["stable_id"]
            names = current.get("names", current["name"]).copy()
            local_name = str(names.pop("local", None) or current["name"].get("local") or "").strip()
            concordances = dict(current.get("concordances") or {})
            if identity == props["stable_id"]:
                if props.get("names"):
                    names = props["names"].copy()
                    local_name = str(names.pop("local", None) or local_name).strip()
                if props.get("concordances"):
                    concordances = dict(props["concordances"])
            enr = enrichment_db.get(identity) if isinstance(enrichment_db.get(identity), dict) else {}
            if not concordances.get("wd") and enr.get("wd"):
                concordances["wd"] = enr["wd"]
            if not concordances.get("gn") and enr.get("gn"):
                concordances["gn"] = enr["gn"]
            wd_id = concordances.get("wd") if isinstance(concordances.get("wd"), str) and str(concordances.get("wd")).startswith("Q") else None
            wd_claims = (external_db.get(wd_id) or {}).get("_claims", {}) if wd_id else {}
            if not concordances.get("gn") and wd_claims.get("gn"):
                concordances["gn"] = wd_claims["gn"]
            if identity in overrides:
                names.update(overrides[identity])
            en_fallback = str(names.get("en") or current["name"].get("en") or "").strip()
            if en_fallback and en_fallback == local_name and "en" not in names:
                en_fallback = ""
            entry = (names, concordances, en_fallback, local_name)
            if identity in entities and entities[identity] != entry:
                raise ValueError(f"Conflicting translations for {identity}")
            entities[identity] = entry
            if identity not in entity_meta:
                meta = {}
                scheme = str(current.get("code_scheme") or "").strip()
                code_val = str(current.get("code") or "").strip()
                if level == "country" and len(code_val) == 2:
                    meta["iso"] = code_val.upper()
                elif wd_claims.get("iso"):
                    meta["iso"] = str(wd_claims["iso"]).upper()
                iso3 = enr.get("iso3") or wd_claims.get("iso3")
                if level == "country" and iso3:
                    meta["iso3"] = str(iso3).upper()
                if scheme and code_val and scheme not in ("wof", "iso3166-1"):
                    meta["code_scheme"] = scheme
                    meta["code"] = code_val
                if wd_id:
                    meta["wd"] = wd_id
                gn_val = concordances.get("gn")
                if gn_val is not None and str(gn_val).strip().isdigit():
                    meta["gn"] = int(str(gn_val).strip())
                entity_meta[identity] = meta
                entity_level[identity] = level

    def make_node(sid: str, label: str) -> dict:
        node = {"name": label}
        node.update(entity_meta.get(sid, {}))
        return node

    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / "packs"
        staged.mkdir()
        manifest = {"schema_version": 1, "identity_schema": 1, "languages": {}}
        coverage = {
            "total_entities": len(entities),
            "definition": "verified_count = entries where >=2 independent sources agree",
            "languages": {},
        }
        conflicts_report = {}
        for locale in languages:
            rules = lang_rules.get(locale, {})
            src_priority = rules.get("source_priority")
            req_non_ascii = bool(rules.get("require_non_ascii", False))
            script_re = rules.get("script_regex")
            resolved_names = {}
            fallback_langs = {}
            verified_count = 0
            lang_conflicts = []
            counts = {
                "cldr": 0,
                "wof": 0,
                "geonames": 0,
                "osm": 0,
                "wikidata": 0,
                "wikidata_sitelink": 0,
                "web_evidence": 0,
                "transliteration": 0,
                "english_fallback": 0,
                "local_fallback": 0,
            }
            for identity, (names, concordances, en_fallback, local_name) in entities.items():
                iso_code = entity_meta.get(identity, {}).get("iso")
                cands = collect_source_candidates(
                    names,
                    concordances,
                    locale,
                    external_db,
                    osm_dict=osm_db,
                    identity=identity,
                    iso_code=iso_code,
                    require_non_ascii=req_non_ascii,
                    script_re=script_re,
                    trans_dict=trans_db,
                )
                value, actual_lang, source = resolve_entity_name(
                    names,
                    concordances,
                    locale,
                    en_fallback,
                    local_name,
                    external_db,
                    identity=identity,
                    source_priority=src_priority,
                    require_non_ascii=req_non_ascii,
                    script_re=script_re,
                    osm_dict=osm_db,
                    iso_code=iso_code,
                    trans_dict=trans_db,
                )
                resolved_names[identity] = value
                if actual_lang != locale:
                    fallback_langs[identity] = actual_lang
                counts[source] = counts.get(source, 0) + 1

                # Cross-verification: >=2 independent authoritative/evidence sources agree (excluding transliteration)
                auth_cands = {k: v for k, v in cands.items() if k != "transliteration"}
                if len(auth_cands) >= 2:
                    norm_buckets: dict[str, list[str]] = {}
                    for src_k, val_s in auth_cands.items():
                        norm_k = " ".join(val_s.strip().lower().split())
                        norm_buckets.setdefault(norm_k, []).append(src_k)
                    if any(len(srcs) >= 2 for srcs in norm_buckets.values()):
                        verified_count += 1
                    auth_vals = {
                        " ".join(auth_cands[s].strip().lower().split())
                        for s in ("cldr", "wikidata", "geonames", "osm")
                        if s in auth_cands
                    }
                    if len(auth_vals) > 1 and entity_level.get(identity) in ("adm0", "adm1", "adm2"):
                        lang_conflicts.append({
                            "stable_id": identity,
                            "level": entity_level.get(identity),
                            "chosen": {"source": source, "value": value},
                            "candidates": {s: cands[s] for s in ("cldr", "wikidata", "geonames", "osm", "wof") if s in cands},
                        })

            adm0_tree = {}
            for a0_id, a1_id, a2_id, a3_id, a4_id in hierarchies:
                if not a0_id:
                    continue
                parent_node = adm0_tree.setdefault(a0_id, make_node(a0_id, resolved_names[a0_id]))
                parent_id = a0_id
                for lvl_key, nid in (("adm1", a1_id), ("adm2", a2_id), ("adm3", a3_id), ("adm4", a4_id)):
                    if nid and nid != parent_id:
                        parent_node = parent_node.setdefault(lvl_key, {}).setdefault(
                            nid, make_node(nid, resolved_names[nid])
                        )
                        parent_id = nid

            pack = {
                "schema_version": 1,
                "identity_schema": 1,
                "lang": locale,
                "adm0": adm0_tree,
            }
            file = staged / (locale + ".json")
            file.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            raw = file.read_bytes()
            manifest["languages"][locale] = {
                "file": file.name,
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "entries_count": len(resolved_names),
            }
            coverage["languages"][locale] = {
                "entries_count": len(resolved_names),
                "verified_count": verified_count,
                **counts,
            }
            if lang_conflicts:
                conflicts_report[locale] = lang_conflicts

        # Build language-independent reverse identifier index (entities_index.json)
        parent_of = {}
        for a0_id, a1_id, a2_id, a3_id, a4_id in hierarchies:
            prev = a0_id
            for nid in (a1_id, a2_id, a3_id, a4_id):
                if nid and nid != prev:
                    if prev:
                        parent_of.setdefault(nid, prev)
                    prev = nid

        idx_entities = {}
        by_iso, by_wd, by_gn, by_code = {}, {}, {}, {}
        for sid, meta in entity_meta.items():
            rec = {"level": entity_level.get(sid, ""), "parent_id": parent_of.get(sid)}
            rec.update(meta)
            idx_entities[sid] = rec
            if meta.get("iso"):
                by_iso.setdefault(meta["iso"], sid)
            if meta.get("wd"):
                by_wd.setdefault(meta["wd"], sid)
            if meta.get("gn") is not None:
                by_gn.setdefault(str(meta["gn"]), sid)
            if meta.get("code_scheme") and meta.get("code"):
                by_code.setdefault(f"{meta['code_scheme']}:{meta['code']}", sid)
        entities_index = {
            "schema_version": 1,
            "identity_schema": 1,
            "total_entities": len(idx_entities),
            "entities": idx_entities,
            "by_iso": by_iso,
            "by_wd": by_wd,
            "by_gn": by_gn,
            "by_code": by_code,
        }
        (staged / "entities_index.json").write_text(
            json.dumps(entities_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (staged / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (staged / "coverage_report.json").write_text(
            json.dumps(coverage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        (staged / "conflicts_report.json").write_text(
            json.dumps(conflicts_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.rename(staged, output)
    print(f"Published Schema 1 dictionaries for {len(entities)} identities to {output}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(ROOT))
    parser.add_argument("--output")
    parser.add_argument("--input", help="Canonical identity/name input for this dataset")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--concordances", type=Path, help="Path to concordances_i18n.json")
    parser.add_argument("--enrichment", type=Path, help="Path to concordance_enrichment.json")
    parser.add_argument("--evidence", type=Path, help="Path to evidence_translations.json")
    parser.add_argument("--osm", type=Path, help="Path to osm_i18n.json")
    parser.add_argument("--transliterations", type=Path, help="Path to transliterations_i18n.json")
    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="enable_osm", action="store_const", const=True, help="Enable optional ODbL-1.0 OSM cache (`osm_i18n.json`)")
    osm_grp.add_argument("--disable-osm", dest="enable_osm", action="store_const", const=False, help="Disable ODbL-1.0 OSM cache")
    dr_grp = parser.add_mutually_exclusive_group()
    dr_grp.add_argument("--enable-dr5hn", dest="enable_dr5hn", action="store_const", const=True, help="Enable optional ODbL-1.0 dr5hn source")
    dr_grp.add_argument("--disable-dr5hn", dest="enable_dr5hn", action="store_const", const=False, help="Disable ODbL-1.0 dr5hn source")
    args = parser.parse_args()
    build_split_i18n_packs(
        args.root,
        args.output,
        args.input,
        args.config,
        args.concordances,
        args.enrichment,
        args.evidence,
        args.osm,
        args.transliterations,
        enable_osm=args.enable_osm,
        enable_dr5hn=args.enable_dr5hn,
    )
