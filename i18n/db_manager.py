#!/usr/bin/env python3
"""
TerraBound SQLite Multilingual Warehouse Manager (`terrabound_i18n.db`):
Centralizes all entities, hierarchical relationships, international/national
identifiers (ISO 3166-1/2, Wikidata, GeoNames, OSM, GB/T 2260, WOF),
multi-source candidate translations, priorities, cross-verification, and manual
overrides in a single SQLite database, exporting clean runtime JSON packs
(without `fallback_langs`).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from geojson_stream import features as geojson_features
from transliterator import (
    has_untranslated_foreign_admin_prefix,
    normalize_zh_simplified,
    normalize_zhhk_traditional,
)

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")
DEFAULT_DB = ROOT / "data/i18n_work/terrabound_i18n.db"
DEFAULT_EXPORT_DIR = ROOT / "data/i18n"

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS entities (
    stable_id TEXT PRIMARY KEY,
    level TEXT NOT NULL CHECK(level IN ('adm0', 'adm1', 'adm2', 'adm3', 'adm4')),
    parent_id TEXT REFERENCES entities(stable_id),
    country_code TEXT NOT NULL,
    source_id TEXT,
    code_scheme TEXT,
    local_code TEXT,
    local_type TEXT,
    en_default TEXT,
    local_default TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_entities_country_level ON entities(country_code, level);
CREATE INDEX IF NOT EXISTS idx_entities_parent ON entities(parent_id);
CREATE INDEX IF NOT EXISTS idx_entities_scheme_code ON entities(code_scheme, local_code);

CREATE TABLE IF NOT EXISTS entity_identifiers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL REFERENCES entities(stable_id) ON DELETE CASCADE,
    id_type TEXT NOT NULL,
    id_value TEXT NOT NULL,
    provenance TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 1.0,
    UNIQUE(stable_id, id_type, id_value)
);

CREATE INDEX IF NOT EXISTS idx_ident_lookup ON entity_identifiers(id_type, id_value);
CREATE INDEX IF NOT EXISTS idx_ident_sid ON entity_identifiers(stable_id);

CREATE TABLE IF NOT EXISTS sources (
    source_code TEXT PRIMARY KEY,
    default_priority INTEGER NOT NULL,
    trust_tier TEXT NOT NULL,
    counts_for_verification INTEGER NOT NULL DEFAULT 1,
    description TEXT
);

CREATE TABLE IF NOT EXISTS languages (
    lang_code TEXT PRIMARY KEY,
    lang_name TEXT NOT NULL,
    cldr_locale TEXT,
    require_non_ascii INTEGER NOT NULL DEFAULT 0,
    script_regex TEXT,
    priority_override_json TEXT
);

CREATE TABLE IF NOT EXISTS translations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    stable_id TEXT NOT NULL REFERENCES entities(stable_id) ON DELETE CASCADE,
    lang_code TEXT NOT NULL REFERENCES languages(lang_code),
    source_code TEXT NOT NULL REFERENCES sources(source_code),
    name_value TEXT NOT NULL,
    script_valid INTEGER NOT NULL DEFAULT 1,
    is_preferred INTEGER NOT NULL DEFAULT 0,
    is_selected INTEGER NOT NULL DEFAULT 0,
    raw_tag TEXT,
    evidence_url TEXT,
    evidence_quote TEXT,
    rule_id TEXT,
    input_text TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(stable_id, lang_code, source_code, name_value)
);

CREATE INDEX IF NOT EXISTS idx_trans_sid_lang ON translations(stable_id, lang_code);
CREATE INDEX IF NOT EXISTS idx_trans_lang_src ON translations(lang_code, source_code);
CREATE INDEX IF NOT EXISTS idx_trans_selected ON translations(lang_code, is_selected);

CREATE TABLE IF NOT EXISTS manual_overrides (
    stable_id TEXT NOT NULL REFERENCES entities(stable_id) ON DELETE CASCADE,
    lang_code TEXT NOT NULL REFERENCES languages(lang_code),
    name_value TEXT NOT NULL,
    reason TEXT,
    reviewer TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(stable_id, lang_code)
);

CREATE TABLE IF NOT EXISTS resolved_names (
    stable_id TEXT NOT NULL REFERENCES entities(stable_id) ON DELETE CASCADE,
    lang_code TEXT NOT NULL REFERENCES languages(lang_code),
    final_name TEXT NOT NULL,
    actual_lang TEXT NOT NULL,
    chosen_source TEXT NOT NULL,
    agree_sources_count INTEGER NOT NULL DEFAULT 0,
    is_verified INTEGER NOT NULL DEFAULT 0,
    has_conflict INTEGER NOT NULL DEFAULT 0,
    candidates_json TEXT,
    PRIMARY KEY(stable_id, lang_code)
);

CREATE INDEX IF NOT EXISTS idx_resolved_lang_src ON resolved_names(lang_code, chosen_source);

CREATE TABLE IF NOT EXISTS pipeline_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    stage TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dataset_sha256 TEXT,
    details_json TEXT
);

CREATE TABLE IF NOT EXISTS wikipedia_places (
    page_id INTEGER PRIMARY KEY,
    en_title TEXT NOT NULL,
    wd_qid TEXT,
    country_code TEXT,
    matched_stable_id TEXT REFERENCES entities(stable_id) ON DELETE SET NULL,
    match_method TEXT,
    place_type TEXT,
    lat REAL,
    lon REAL,
    postal_code TEXT,
    area_code TEXT,
    source_category TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_wp_places_country ON wikipedia_places(country_code);
CREATE INDEX IF NOT EXISTS idx_wp_places_sid ON wikipedia_places(matched_stable_id);
CREATE INDEX IF NOT EXISTS idx_wp_places_qid ON wikipedia_places(wd_qid);

CREATE TABLE IF NOT EXISTS wikipedia_place_names (
    page_id INTEGER NOT NULL REFERENCES wikipedia_places(page_id) ON DELETE CASCADE,
    lang_code TEXT NOT NULL,
    name TEXT NOT NULL,
    wiki_lang TEXT NOT NULL,
    PRIMARY KEY(page_id, lang_code)
);

CREATE VIEW IF NOT EXISTS v_conflicts AS
SELECT
    r.lang_code,
    e.country_code,
    e.level,
    r.stable_id,
    r.chosen_source,
    r.final_name,
    r.candidates_json
FROM resolved_names r
JOIN entities e ON e.stable_id = r.stable_id
WHERE r.has_conflict = 1;

CREATE VIEW IF NOT EXISTS v_country_coverage AS
SELECT
    e.country_code,
    r.lang_code,
    COUNT(*) AS total_entities,
    SUM(CASE WHEN r.chosen_source NOT IN ('english_fallback', 'local_fallback', 'transliteration') THEN 1 ELSE 0 END) AS authoritative_count,
    SUM(CASE WHEN r.chosen_source = 'transliteration' THEN 1 ELSE 0 END) AS transliteration_count,
    SUM(CASE WHEN r.chosen_source IN ('english_fallback', 'local_fallback') THEN 1 ELSE 0 END) AS fallback_count,
    SUM(r.is_verified) AS verified_count
FROM resolved_names r
JOIN entities e ON e.stable_id = r.stable_id
GROUP BY e.country_code, r.lang_code;

CREATE VIEW IF NOT EXISTS v_transliterated_review AS
SELECT
    r.lang_code,
    e.country_code,
    e.level,
    r.stable_id,
    e.en_default,
    r.final_name,
    t.rule_id,
    t.input_text
FROM resolved_names r
JOIN entities e ON e.stable_id = r.stable_id
LEFT JOIN translations t
    ON t.stable_id = r.stable_id
   AND t.lang_code = r.lang_code
   AND t.source_code = 'transliteration'
   AND t.is_selected = 1
WHERE r.chosen_source = 'transliteration';
"""

_SOURCE_CATALOG = [
    ("override", 1, "manual", 1, "Manual reviewer override"),
    ("cldr", 10, "authority", 1, "Unicode CLDR territories & subdivisions"),
    ("wikidata", 20, "authority", 1, "Wikidata item labels"),
    ("wikipedia", 25, "authority", 1, "Wikipedia article titles & langlinks"),
    ("wikidata_sitelink", 30, "authority", 1, "Wikidata Wikipedia sitelink title"),
    ("geonames", 40, "authority", 1, "GeoNames alternateNamesV2 / API"),
    ("dr5hn", 45, "community", 1, "dr5hn/countries-states-cities-database (coordinates & translations)"),
    ("osm", 50, "community", 1, "OpenStreetMap Overpass / Nominatim tags"),
    ("wof", 60, "authority", 1, "Who's On First / custom overlay GeoJSON"),
    ("web_evidence", 70, "evidence", 1, "Verified web/Wikipedia substring evidence"),
    ("transliteration", 80, "rule_generated", 0, "Deterministic phonetic transliteration"),
]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def open_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA_SQL)
    return conn


_RE_TRAILING_DISAMBIG = re.compile(r"\s*[（(][^（）()]+[）)]$")
_RE_UNCLOSED_PAREN = re.compile(r"\s*[（(][^（）()]*$")
_RE_ID_NO = re.compile(r"^i\.?d\.?\s*no\.?\s*\d+", re.I)
_RE_LATIN_ALPHA = re.compile(r"[A-Za-z]")
_RE_NON_LATIN_SCRIPTS = re.compile(
    r"[\u0400-\u052f\u0530-\u058f\u0590-\u06ff\u0700-\u07bf\u0900-\u109f"
    r"\u10a0-\u10ff\u1200-\u137f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"
)
_LATIN_LANGS = {"en", "fr", "es", "de"}
_META_TITLE_PREFIXES = (
    "list of ",
    "lists of ",
    "template:",
    "category:",
    "wikipedia:",
    "portal:",
    "file:",
    "module:",
)
_NON_ADMIN_DISAMBIG_SUFFIXES = (
    "(消歧义)",
    "（消歧义）",
    "(消歧義)",
    "（消歧義）",
    "(disambiguation)",
    "(河川)",
    "（河川）",
    "(river)",
    "(山)",
    "（山）",
    "(人物)",
    "（人物）",
)
_GARBAGE_SUBSTRINGS = (
    "页面存档备份",
    "頁面存檔備份",
    "存于互联网档案馆",
    "存於互聯網檔案館",
    "wayback machine",
    "東部基準時",
    "东部标准时间",
)


def sanitize_translation_value(
    val: str,
    lang_code: str,
    source_code: str,
) -> str | None:
    """Clean encyclopedia disambiguators, underscores, unbalanced parens, and script leaks; return None for meta/garbage."""
    s = str(val or "").replace("_", " ").strip()
    s = " ".join(s.split())
    if not s or s == "Unknown":
        return None
    low = s.lower()
    if low.startswith(_META_TITLE_PREFIXES):
        return None
    if any(g in s or g in low for g in _GARBAGE_SUBSTRINGS):
        return None
    if any(low.endswith(suf) or s.endswith(suf) for suf in _NON_ADMIN_DISAMBIG_SUFFIXES):
        return None
    # Reject non-Latin script leaks (CJK/Cyrillic/Arabic/Indic/Sinhala/SE-Asian/etc.) and require Latin letters in en/fr/es/de
    if lang_code in _LATIN_LANGS and (_RE_NON_LATIN_SCRIPTS.search(s) or not _RE_LATIN_ALPHA.search(s)):
        return None
    # Reject statistical/numeric table-cell leaks (e.g. "0.677 (中等")
    if re.match(r"^\d+\.\d+\b", s):
        return None

    # Repair unbalanced opening parenthesis (e.g. "金斯县（国王县" -> "金斯县")
    if s.count("(") > s.count(")") or s.count("（") > s.count("）"):
        s = _RE_UNCLOSED_PAREN.sub("", s).strip()
        if not s or "(" in s or ")" in s or "（" in s or "）" in s:
            return None

    # Strip trailing Wikipedia/Wikidata disambiguation parentheses (preserving CLDR & Canadian "I.D. No. X (Banff)")
    if source_code not in ("override", "cldr"):
        m_par = _RE_TRAILING_DISAMBIG.search(s)
        if m_par:
            stem = s[: m_par.start()].strip()
            if stem and not (source_code == "wof" and _RE_ID_NO.match(stem)):
                s = stem

    # Strip English Wikipedia comma-disambiguated state/country suffix (e.g. "Barahona, Dominican Republic" -> "Barahona")
    if lang_code == "en" and source_code in ("wikipedia", "wikidata_sitelink") and "," in s:
        head = s.split(",", 1)[0].strip()
        if len(head) >= 2:
            s = head

    if source_code != "override":
        if lang_code == "zh":
            s = normalize_zh_simplified(s)
        elif lang_code == "zh-hk" and source_code != "cldr":
            s = normalize_zhhk_traditional(s)

    return s.strip() or None


def is_script_valid(val: str, require_non_ascii: bool, script_re: re.Pattern | None) -> bool:
    s = str(val or "").strip()
    if not s or s == "Unknown":
        return False
    if require_non_ascii and s.isascii():
        return False
    if script_re is not None and not script_re.search(s):
        return False
    return True


def resolve_source_switches(
    cfg: dict[str, Any] | None = None,
    *,
    enable_osm: bool | None = None,
    enable_dr5hn: bool | None = None,
) -> dict[str, bool]:
    """Resolve on/off switches for optional ODbL sources (`osm`, `dr5hn`)."""
    if cfg is None and DEFAULT_CONFIG.is_file():
        cfg = json.loads(DEFAULT_CONFIG.read_text(encoding="utf-8"))
    raw = (cfg or {}).get("source_switches") or {}
    osm_on = bool(raw.get("osm", False)) if enable_osm is None else bool(enable_osm)
    dr5hn_on = bool(raw.get("dr5hn", False)) if enable_dr5hn is None else bool(enable_dr5hn)
    return {"osm": osm_on, "dr5hn": dr5hn_on}


def add_source_switch_args(parser: argparse.ArgumentParser) -> None:
    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="enable_osm", action="store_const", const=True, help="Enable optional ODbL-1.0 OpenStreetMap (`osm`) i18n source")
    osm_grp.add_argument("--disable-osm", dest="enable_osm", action="store_const", const=False, help="Disable ODbL-1.0 OpenStreetMap (`osm`) i18n source")
    dr_grp = parser.add_mutually_exclusive_group()
    dr_grp.add_argument("--enable-dr5hn", dest="enable_dr5hn", action="store_const", const=True, help="Enable optional ODbL-1.0 CSC-DB (`dr5hn`) i18n source")
    dr_grp.add_argument("--disable-dr5hn", dest="enable_dr5hn", action="store_const", const=False, help="Disable ODbL-1.0 CSC-DB (`dr5hn`) i18n source")


def sync_config_to_db(conn: sqlite3.Connection, config_path: Path) -> tuple[dict, dict[str, dict]]:
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    default_priority = cfg.get(
        "default_source_priority",
        ["cldr", "wikidata", "wikidata_sitelink", "geonames", "osm", "wof", "web_evidence", "transliteration"],
    )
    priority_map = {"override": 1}
    for idx, src in enumerate(default_priority, 1):
        priority_map[src] = idx * 10

    for src_code, default_prio, tier, counts_ver, desc in _SOURCE_CATALOG:
        prio = priority_map.get(src_code, default_prio)
        conn.execute(
            """
            INSERT INTO sources(source_code, default_priority, trust_tier, counts_for_verification, description)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(source_code) DO UPDATE SET
                default_priority = excluded.default_priority,
                trust_tier = excluded.trust_tier,
                counts_for_verification = excluded.counts_for_verification,
                description = excluded.description
            """,
            (src_code, prio, tier, counts_ver, desc),
        )

    lang_rules: dict[str, dict] = {}
    for item in cfg.get("languages", []):
        code = item["code"]
        req_na = 1 if item.get("require_non_ascii", False) else 0
        pat = item.get("script_regex")
        prio_ov = json.dumps(item["source_priority"]) if "source_priority" in item else None
        conn.execute(
            """
            INSERT INTO languages(lang_code, lang_name, cldr_locale, require_non_ascii, script_regex, priority_override_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(lang_code) DO UPDATE SET
                lang_name = excluded.lang_name,
                cldr_locale = excluded.cldr_locale,
                require_non_ascii = excluded.require_non_ascii,
                script_regex = excluded.script_regex,
                priority_override_json = excluded.priority_override_json
            """,
            (code, item.get("name", code), item.get("cldr"), req_na, pat, prio_ov),
        )
        lang_rules[code] = {
            "require_non_ascii": bool(req_na),
            "script_regex": re.compile(pat) if pat else None,
            "source_priority": list(item.get("source_priority", default_priority)),
        }

    now = utc_now()
    for sid, ov_map in (cfg.get("overrides") or {}).items():
        if not isinstance(ov_map, dict):
            continue
        exists = conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone()
        if not exists:
            continue
        for lang_code, val in ov_map.items():
            if lang_code in lang_rules and val:
                conn.execute(
                    """
                    INSERT INTO manual_overrides(stable_id, lang_code, name_value, reason, reviewer, updated_at)
                    VALUES (?, ?, ?, 'config.json overrides', 'config', ?)
                    ON CONFLICT(stable_id, lang_code) DO UPDATE SET
                        name_value = excluded.name_value,
                        updated_at = excluded.updated_at
                    """,
                    (sid, lang_code, str(val).strip(), now),
                )
    conn.commit()
    return cfg, lang_rules


def upsert_identifier(
    conn: sqlite3.Connection, sid: str, id_type: str, id_value: Any, provenance: str, confidence: float = 1.0
) -> None:
    if id_value is None:
        return
    val = str(id_value).strip()
    if not val:
        return
    conn.execute(
        """
        INSERT INTO entity_identifiers(stable_id, id_type, id_value, provenance, confidence)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(stable_id, id_type, id_value) DO NOTHING
        """,
        (sid, id_type, val, provenance, confidence),
    )


def upsert_translation(
    conn: sqlite3.Connection,
    sid: str,
    lang_code: str,
    source_code: str,
    name_value: str,
    lang_rules: dict[str, dict],
    now: str,
    *,
    is_preferred: int = 0,
    raw_tag: str | None = None,
    evidence_url: str | None = None,
    evidence_quote: str | None = None,
    rule_id: str | None = None,
    input_text: str | None = None,
) -> None:
    if lang_code not in lang_rules:
        return
    clean_val = sanitize_translation_value(name_value, lang_code, source_code)
    if not clean_val:
        return
    val = clean_val
    rules = lang_rules[lang_code]
    valid = 1 if is_script_valid(val, rules["require_non_ascii"], rules["script_regex"]) else 0
    conn.execute(
        """
        INSERT INTO translations(
            stable_id, lang_code, source_code, name_value, script_valid,
            is_preferred, raw_tag, evidence_url, evidence_quote, rule_id, input_text, updated_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(stable_id, lang_code, source_code, name_value) DO UPDATE SET
            script_valid = excluded.script_valid,
            is_preferred = MAX(translations.is_preferred, excluded.is_preferred),
            raw_tag = COALESCE(excluded.raw_tag, translations.raw_tag),
            evidence_url = COALESCE(excluded.evidence_url, translations.evidence_url),
            evidence_quote = COALESCE(excluded.evidence_quote, translations.evidence_quote),
            rule_id = COALESCE(excluded.rule_id, translations.rule_id),
            input_text = COALESCE(excluded.input_text, translations.input_text),
            updated_at = excluded.updated_at
        """,
        (sid, lang_code, source_code, val, valid, is_preferred, raw_tag, evidence_url, evidence_quote, rule_id, input_text, now),
    )


def import_geojson(conn: sqlite3.Connection, geojson_path: Path, lang_rules: dict[str, dict]) -> int:
    now = utc_now()
    seen: set[str] = set()
    count = 0
    for feat in geojson_features(geojson_path):
        props = feat.get("properties") or {}
        if props.get("schema_version") != 1:
            raise ValueError("Expected Schema 1 GeoJSON")
        a0 = props.get("adm0") or {}
        c_code = str(a0.get("code", "")).upper().strip()
        a1 = props.get("adm1")
        a2 = props.get("adm2")
        a3 = props.get("adm3")

        parent_chain: dict[str, str | None] = {
            "adm0": None,
            "adm1": a0.get("stable_id") if a0 else None,
            "adm2": (a1 or a0).get("stable_id") if (a1 or a0) else None,
            "adm3": (a2 or a1 or a0).get("stable_id") if (a2 or a1 or a0) else None,
            "adm4": (a3 or a2 or a1 or a0).get("stable_id") if (a3 or a2 or a1 or a0) else None,
        }

        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            unit = props.get(level)
            if not unit:
                continue
            sid = unit["stable_id"]
            if sid in seen:
                continue
            seen.add(sid)
            parent_id = parent_chain[level]
            if parent_id == sid:
                parent_id = a0.get("stable_id")
                if parent_id == sid:
                    parent_id = None

            name_obj = unit.get("name") or {}
            en_def = str(name_obj.get("en") or "").strip() or None
            loc_def = str(name_obj.get("local") or "").strip() or None
            scheme = str(unit.get("code_scheme") or "").strip() or None
            lcode = str(unit.get("code") or "").strip() or None
            ltype = str(unit.get("local_type") or "").strip() or None
            src_id = props.get("source_id") if sid == props.get("stable_id") else None

            conn.execute(
                """
                INSERT INTO entities(stable_id, level, parent_id, country_code, source_id, code_scheme, local_code, local_type, en_default, local_default, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stable_id) DO UPDATE SET
                    level = excluded.level,
                    parent_id = excluded.parent_id,
                    country_code = excluded.country_code,
                    source_id = COALESCE(excluded.source_id, entities.source_id),
                    code_scheme = excluded.code_scheme,
                    local_code = excluded.local_code,
                    local_type = COALESCE(excluded.local_type, entities.local_type),
                    en_default = COALESCE(excluded.en_default, entities.en_default),
                    local_default = COALESCE(excluded.local_default, entities.local_default),
                    updated_at = excluded.updated_at
                """,
                (sid, level, parent_id, c_code, src_id, scheme, lcode, ltype, en_def, loc_def, now),
            )
            count += 1

            if level == "adm0" and len(c_code) == 2:
                upsert_identifier(conn, sid, "iso3166_1_a2", c_code, "wof")
            elif scheme and lcode:
                upsert_identifier(conn, sid, scheme, lcode, scheme)

            conc = dict(unit.get("concordances") or {})
            if sid == props.get("stable_id") and props.get("concordances"):
                conc.update({k: v for k, v in props["concordances"].items() if v is not None})
            if conc.get("wd") and str(conc["wd"]).startswith("Q"):
                upsert_identifier(conn, sid, "wd", conc["wd"], "wof")
            if conc.get("gn") is not None and str(conc["gn"]).strip().isdigit():
                upsert_identifier(conn, sid, "gn", str(conc["gn"]).strip(), "wof")

            names_map = dict(unit.get("names") or name_obj)
            if sid == props.get("stable_id") and props.get("names"):
                names_map = dict(props["names"])
            for lang_code, val in names_map.items():
                if lang_code in lang_rules and isinstance(val, str):
                    upsert_translation(conn, sid, lang_code, "wof", val, lang_rules, now)
    conn.commit()
    return count


def import_existing_caches(
    conn: sqlite3.Connection,
    data_dir: Path,
    lang_rules: dict[str, dict],
    switches: dict[str, bool] | None = None,
) -> None:
    eff_switches = switches if switches is not None else resolve_source_switches()
    now = utc_now()

    # 1. concordance_enrichment.json -> entity_identifiers
    enr_path = data_dir / "concordance_enrichment.json"
    if enr_path.is_file():
        enr_db = json.loads(enr_path.read_text(encoding="utf-8"))
        for sid, rec in enr_db.items():
            if not isinstance(rec, dict):
                continue
            if not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                continue
            if rec.get("wd") and str(rec["wd"]).startswith("Q"):
                upsert_identifier(conn, sid, "wd", rec["wd"], rec.get("wd_match") or "wikidata_enrichment")
            if rec.get("gn") is not None and str(rec["gn"]).isdigit():
                upsert_identifier(conn, sid, "gn", str(rec["gn"]), rec.get("gn_match") or "geonames_enrichment")
            if rec.get("iso3"):
                upsert_identifier(conn, sid, "iso3166_1_a3", str(rec["iso3"]).upper(), "wikidata_p298")
        print(f"Imported identifiers from {enr_path}", flush=True)

    # 2. concordances_i18n.json -> CLDR, Wikidata (labels + sitelinks + _claims), GeoNames
    conc_path = data_dir / "concordances_i18n.json"
    if conc_path.is_file():
        conc_db = json.loads(conc_path.read_text(encoding="utf-8"))
        wd_to_sids: dict[str, list[str]] = {}
        gn_to_sids: dict[str, list[str]] = {}
        for r in conn.execute("SELECT stable_id, id_type, id_value FROM entity_identifiers WHERE id_type IN ('wd','gn')"):
            if r["id_type"] == "wd":
                wd_to_sids.setdefault(r["id_value"], []).append(r["stable_id"])
            else:
                gn_to_sids.setdefault(r["id_value"], []).append(r["stable_id"])

        for key, entry in conc_db.items():
            if not isinstance(entry, dict):
                continue
            claims = entry.get("_claims") or {}
            if key.startswith("Q") and key in wd_to_sids:
                for sid in wd_to_sids[key]:
                    if claims.get("gn"):
                        upsert_identifier(conn, sid, "gn", str(claims["gn"]), "wikidata_p1566")
                        gn_to_sids.setdefault(str(claims["gn"]), []).append(sid)
                    if claims.get("iso"):
                        id_t = "iso3166_1_a2" if len(str(claims["iso"])) == 2 else "iso3166_2"
                        upsert_identifier(conn, sid, id_t, str(claims["iso"]).upper(), "wikidata_p300")
                    if claims.get("iso3"):
                        upsert_identifier(conn, sid, "iso3166_1_a3", str(claims["iso3"]).upper(), "wikidata_p298")

        for key, entry in conc_db.items():
            if not isinstance(entry, dict):
                continue
            if key.startswith("COUNTRY_"):
                target_sids = [key] if conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (key,)).fetchone() else []
            elif key.startswith("ISO:"):
                iso_val = key[4:].upper()
                target_sids = [r["stable_id"] for r in conn.execute("SELECT stable_id FROM entity_identifiers WHERE id_type IN ('iso3166_1_a2','iso3166_2') AND id_value = ?", (iso_val,))]
            elif key.startswith("Q"):
                target_sids = wd_to_sids.get(key, [])
            elif key.isdigit():
                target_sids = gn_to_sids.get(key, [])
            else:
                target_sids = []

            for sid in target_sids:
                for lang_code, val_obj in entry.items():
                    if lang_code.startswith("_") or lang_code not in lang_rules:
                        continue
                    if isinstance(val_obj, dict):
                        val = val_obj.get("value")
                        src = val_obj.get("source", "wikidata")
                    else:
                        val, src = val_obj, "wikidata"
                    if val and src in {s[0] for s in _SOURCE_CATALOG}:
                        upsert_translation(conn, sid, lang_code, src, str(val), lang_rules, now)
        print(f"Imported authority translations from {conc_path}", flush=True)

    # 3. osm_i18n.json (gated by source_switches.osm)
    osm_path = data_dir / "osm_i18n.json"
    if osm_path.is_file():
        if not eff_switches.get("osm", False):
            print(f"[SKIP] Skipped {osm_path} (source 'osm' is disabled; pass --enable-osm to import).", flush=True)
        else:
            osm_db = json.loads(osm_path.read_text(encoding="utf-8"))
            for sid, entry in osm_db.items():
                if not isinstance(entry, dict) or not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                    continue
                meta = entry.get("_osm") or {}
                if meta.get("osm_id"):
                    upsert_identifier(conn, sid, "osm", meta["osm_id"], "osm")
                if meta.get("iso"):
                    upsert_identifier(conn, sid, "iso3166_2", str(meta["iso"]).upper(), "osm")
                for lang_code, val_obj in entry.items():
                    if lang_code.startswith("_") or lang_code not in lang_rules:
                        continue
                    val = val_obj.get("value") if isinstance(val_obj, dict) else val_obj
                    if val:
                        upsert_translation(conn, sid, lang_code, "osm", str(val), lang_rules, now)
            print(f"Imported OSM translations from {osm_path}", flush=True)

    # 4. evidence_translations.json
    ev_path = data_dir / "evidence_translations.json"
    if ev_path.is_file():
        ev_db = json.loads(ev_path.read_text(encoding="utf-8"))
        for sid, langs in ev_db.items():
            if not isinstance(langs, dict) or not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                continue
            for lang_code, rec in langs.items():
                if lang_code not in lang_rules or not isinstance(rec, dict):
                    continue
                upsert_translation(
                    conn, sid, lang_code, "web_evidence", rec.get("value", ""), lang_rules, now,
                    evidence_url=rec.get("evidence_url"),
                    evidence_quote=rec.get("evidence_quote"),
                    raw_tag=rec.get("extract_method"),
                )
        print(f"Imported web evidence from {ev_path}", flush=True)

    # 5. transliterations_i18n.json
    tr_path = data_dir / "transliterations_i18n.json"
    if tr_path.is_file():
        tr_db = json.loads(tr_path.read_text(encoding="utf-8"))
        for sid, langs in tr_db.items():
            if not isinstance(langs, dict) or not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                continue
            for lang_code, rec in langs.items():
                if lang_code not in lang_rules or not isinstance(rec, dict):
                    continue
                upsert_translation(
                    conn, sid, lang_code, "transliteration", rec.get("value", ""), lang_rules, now,
                    rule_id=rec.get("rule"),
                    input_text=rec.get("input"),
                )
        print(f"Imported transliterations from {tr_path}", flush=True)

    conn.commit()


_RE_CN_ADMIN_SUFFIX = re.compile(r"(特别行政区|自治区|自治州|自治县|地区|林区|新区|矿区|省|市|区|县|旗|盟|镇|乡|街道)$")


def _cn_stem_and_suffix(name: str) -> tuple[str, str]:
    s = str(name or "").strip()
    m = _RE_CN_ADMIN_SUFFIX.search(s)
    if m and m.start() > 0:
        return s[: m.start()], m.group(1)
    return s, ""


def sanitize_existing_db(conn: sqlite3.Connection, lang_rules: dict[str, dict]) -> dict[str, int]:
    """Retroactively sanitize existing translations and purge false-positive non-WOF matches on authoritative CN overlays."""
    stats = {"deleted_garbage": 0, "updated_sanitized": 0, "purged_cn_false_sources": 0, "purged_cn_bad_ids": 0}

    # 1. Purge false-positive external sources on authoritative CN custom overlays (including parent adm1/adm2 with code_scheme='gb2260')
    cn_entities = {
        r["stable_id"]: (r["level"], r["local_default"] or "", r["en_default"] or "")
        for r in conn.execute(
            "SELECT stable_id, level, local_default, en_default FROM entities "
            "WHERE country_code = 'CN' AND ((source_id IS NOT NULL AND source_id NOT LIKE 'wof:%') OR (code_scheme IS NOT NULL AND code_scheme NOT IN ('wof', 'iso3166-1')))"
        )
    }
    if cn_entities:
        try:
            from pypinyin import lazy_pinyin as _lazy_py
        except ImportError:
            _lazy_py = None
        _CN_ROMAN_EXCEPTIONS = {
            "陕西": "shaanxi", "内蒙古": "innermongolia", "西藏": "tibet", "新疆维吾尔": "xinjiang",
            "广西壮族": "guangxi", "宁夏回族": "ningxia", "香港": "hongkong", "澳门": "macau",
            "哈尔滨": "harbin", "乌鲁木齐": "urumqi", "呼和浩特": "hohhot", "拉萨": "lhasa",
        }
        bad_sid_sources: set[tuple[str, str]] = set()
        bad_wof_foreign_ids: list[tuple[int,]] = []
        for r in conn.execute(
            """
            SELECT id, stable_id, lang_code, source_code, name_value
            FROM translations
            WHERE stable_id LIKE 'CN_%'
            """
        ):
            sid = r["stable_id"]
            if sid not in cn_entities:
                continue
            lvl, loc_zh, en_def = cn_entities[sid]
            src = r["source_code"]
            lc = r["lang_code"]
            raw_v = r["name_value"] or ""
            if src == "wof":
                # Guard against false-positive WOF spatial enrichment on foreign tags (e.g. CN_230102 道里区 -> en='Fuyang', ja='阜陽')
                if lc != "zh" and loc_zh and lvl in ("adm2", "adm3", "adm4"):
                    loc_stem, _ = _cn_stem_and_suffix(loc_zh)
                    if lc == "ja" and any("\u4e00" <= ch <= "\u9fff" for ch in raw_v):
                        ja_simp = normalize_zh_simplified(raw_v)
                        ja_stem, _ = _cn_stem_and_suffix(ja_simp)
                        if loc_stem and ja_stem and loc_stem not in ja_stem and ja_stem not in loc_stem:
                            bad_wof_foreign_ids.append((r["id"],))
                    elif lc in _LATIN_LANGS and _lazy_py is not None and loc_stem and loc_stem not in _CN_ROMAN_EXCEPTIONS:
                        py_stem = "".join(p for p in _lazy_py(loc_stem) if p.isalpha()).lower()
                        en_letters = re.sub(r"[^a-z]", "", raw_v.lower())
                        if py_stem and len(py_stem) >= 3 and py_stem[:3] not in en_letters:
                            bad_wof_foreign_ids.append((r["id"],))
                continue
            if src not in ("wikidata", "wikidata_sitelink", "wikipedia", "geonames", "dr5hn", "osm", "web_evidence"):
                continue
            # River false-positives (e.g. Qi River / Qujiang River / 河川 on districts)
            if ("河川" in raw_v or raw_v.endswith(" River")) and "River" not in en_def:
                bad_sid_sources.add((sid, src))
                continue
            if lc == "zh" and loc_zh:
                clean_v = re.sub(r"\s*[（(][^（）()]*[）)]$", "", raw_v).strip()
                if clean_v == loc_zh:
                    continue
                loc_stem, loc_suf = _cn_stem_and_suffix(loc_zh)
                val_stem, val_suf = _cn_stem_and_suffix(clean_v)
                stem_ok = bool(loc_stem and val_stem and (loc_stem == val_stem or loc_stem in val_stem or val_stem in loc_stem))
                suf_clash = bool(loc_suf and val_suf and loc_suf != val_suf)
                if not stem_ok or suf_clash:
                    bad_sid_sources.add((sid, src))

        # Also reject Cebuano-bot GeoNames mirror stubs on CN entities where `wikidata` lacks any `zh` label
        # (e.g. `Huangguashan` on 永川区, `Mashan Xiang` on 临安区, `Liaocheng Shi` stub vs `Liaocheng`)
        for (sid,) in conn.execute(
            """
            SELECT DISTINCT t.stable_id
            FROM translations t
            WHERE t.stable_id LIKE 'CN_%' AND t.source_code = 'wikidata'
              AND NOT EXISTS (
                  SELECT 1 FROM translations tz
                  WHERE tz.stable_id = t.stable_id AND tz.source_code = 'wikidata' AND tz.lang_code = 'zh'
              )
            """
        ):
            if sid in cn_entities:
                bad_sid_sources.add((sid, "wikidata"))

        if bad_wof_foreign_ids:
            conn.executemany("DELETE FROM translations WHERE id = ?", bad_wof_foreign_ids)
            stats["purged_cn_false_sources"] += len(bad_wof_foreign_ids)

        if bad_sid_sources:
            for sid, src in sorted(bad_sid_sources):
                cur = conn.execute(
                    "DELETE FROM translations WHERE stable_id = ? AND source_code = ?",
                    (sid, src),
                )
                stats["purged_cn_false_sources"] += cur.rowcount
                if src in ("wikidata", "wikidata_sitelink"):
                    c_id = conn.execute(
                        "DELETE FROM entity_identifiers WHERE stable_id = ? AND id_type = 'wd' AND provenance != 'wof'",
                        (sid,),
                    )
                    stats["purged_cn_bad_ids"] += c_id.rowcount
                elif src == "geonames":
                    c_id = conn.execute(
                        "DELETE FROM entity_identifiers WHERE stable_id = ? AND id_type = 'gn' AND provenance != 'wof'",
                        (sid,),
                    )
                    stats["purged_cn_bad_ids"] += c_id.rowcount

    # 2. Sanitize all remaining translation rows in-place
    to_delete: list[tuple[int,]] = []
    to_update: list[tuple[str, int, int]] = []
    rows = conn.execute(
        "SELECT id, stable_id, lang_code, source_code, name_value FROM translations"
    ).fetchall()
    existing_keys = {
        (r["stable_id"], r["lang_code"], r["source_code"], r["name_value"]): r["id"]
        for r in rows
    }
    for r in rows:
        tid = r["id"]
        sid = r["stable_id"]
        lc = r["lang_code"]
        src = r["source_code"]
        orig = r["name_value"]
        cleaned = sanitize_translation_value(orig, lc, src)
        if not cleaned:
            to_delete.append((tid,))
            continue
        if lc == "en" and src not in ("override", "cldr", "wof") and has_untranslated_foreign_admin_prefix(cleaned):
            to_delete.append((tid,))
            continue
        if cleaned != orig:
            dup_key = (sid, lc, src, cleaned)
            if dup_key in existing_keys and existing_keys[dup_key] != tid:
                to_delete.append((tid,))
            else:
                existing_keys[dup_key] = tid
                rule = lang_rules.get(lc)
                valid = 1 if (rule and is_script_valid(cleaned, rule["require_non_ascii"], rule["script_regex"])) else 0
                to_update.append((cleaned, valid, tid))

    if to_delete:
        conn.executemany("DELETE FROM translations WHERE id = ?", to_delete)
        stats["deleted_garbage"] = len(to_delete)
    if to_update:
        conn.executemany(
            "UPDATE translations SET name_value = ?, script_valid = ? WHERE id = ?",
            to_update,
        )
        stats["updated_sanitized"] = len(to_update)
    conn.commit()
    return stats


def resolve_all(conn: sqlite3.Connection, switches: dict[str, bool] | None = None) -> None:
    """Materialize `resolved_names` & update `translations.is_selected` inside SQLite."""
    eff_switches = switches if switches is not None else resolve_source_switches()
    disabled_sources = {src for src, enabled in eff_switches.items() if not enabled}
    source_meta = {
        r["source_code"]: (r["default_priority"], bool(r["counts_for_verification"]))
        for r in conn.execute("SELECT source_code, default_priority, counts_for_verification FROM sources")
    }
    lang_rows = conn.execute("SELECT lang_code, priority_override_json FROM languages").fetchall()
    entities = {
        r["stable_id"]: (
            r["level"],
            r["en_default"] or "",
            r["local_default"] or "",
            r["source_id"] or "",
            r["code_scheme"] or "",
        )
        for r in conn.execute("SELECT stable_id, level, en_default, local_default, source_id, code_scheme FROM entities")
    }
    overrides = {
        (r["stable_id"], r["lang_code"]): r["name_value"]
        for r in conn.execute("SELECT stable_id, lang_code, name_value FROM manual_overrides")
    }

    # Load all valid translations from enabled sources grouped by (stable_id, lang_code) -> {source_code: name_value}
    by_sid_lang: dict[tuple[str, str], dict[str, tuple[int, str]]] = {}
    for r in conn.execute(
        "SELECT id, stable_id, lang_code, source_code, name_value FROM translations WHERE script_valid = 1 ORDER BY is_preferred DESC, id ASC"
    ):
        if r["source_code"] in disabled_sources:
            continue
        key = (r["stable_id"], r["lang_code"])
        bucket = by_sid_lang.setdefault(key, {})
        if r["source_code"] not in bucket:
            bucket[r["source_code"]] = (r["id"], r["name_value"])

    conn.execute("UPDATE translations SET is_selected = 0")
    conn.execute("DELETE FROM resolved_names")

    resolved_rows = []
    selected_ids: list[tuple[int,]] = []
    default_order = [
        k for k, _ in sorted(source_meta.items(), key=lambda x: x[1][0]) if k not in disabled_sources
    ]

    for lr in lang_rows:
        lang = lr["lang_code"]
        raw_order = json.loads(lr["priority_override_json"]) if lr["priority_override_json"] else default_order
        order = [s for s in raw_order if s not in disabled_sources]
        if "override" not in order:
            order = ["override"] + list(order)

        for sid, (level, en_def, loc_def, source_id, code_scheme) in entities.items():
            cands_with_id = dict(by_sid_lang.get((sid, lang), {}))
            if (sid, lang) in overrides:
                cands_with_id["override"] = (-1, overrides[(sid, lang)])

            # For authoritative custom overlays (e.g. Tianditu `tianditu:...` or `code_scheme='gb2260'`),
            # keep the overlay's native name (`wof` candidate matching `local_default`) authoritative.
            is_custom_overlay = bool(
                (source_id and not source_id.startswith("wof:"))
                or (code_scheme and code_scheme not in ("wof", "iso3166-1"))
            )
            eff_order = order
            if (
                is_custom_overlay
                and level != "adm0"
                and "wof" in cands_with_id
                and loc_def
                and cands_with_id["wof"][1] == loc_def
            ):
                eff_order = ["override", "wof"] + [s for s in order if s not in ("override", "wof")]

            chosen_src, chosen_val, actual_lang = None, None, lang
            chosen_tid = None
            for src in eff_order:
                if src in cands_with_id:
                    cand_tid, cand_val = cands_with_id[src]
                    # Prevent untranslated foreign administrative titles on Wikidata/OSM (e.g.
                    # "Njësia administrative Cërrik", "Municipio de Caranavi") from overwriting clean WOF English names.
                    if (
                        lang == "en"
                        and src not in ("override", "cldr", "wof")
                        and en_def
                        and not has_untranslated_foreign_admin_prefix(en_def)
                        and has_untranslated_foreign_admin_prefix(cand_val)
                    ):
                        continue
                    chosen_tid, chosen_val = cand_tid, cand_val
                    chosen_src = src
                    break

            if chosen_val is None:
                # Try English fallback from resolved/valid en or entity en_default (excluding placeholder "Unknown")
                en_cands = by_sid_lang.get((sid, "en"), {})
                en_best = None
                for src in order:
                    if src in en_cands:
                        en_best = en_cands[src][1]
                        break
                if (
                    not en_best
                    and en_def
                    and en_def != "Unknown"
                    and not _RE_NON_LATIN_SCRIPTS.search(en_def)
                    and _RE_LATIN_ALPHA.search(en_def)
                ):
                    en_best = en_def
                if en_best:
                    chosen_val = en_best
                    actual_lang = "en"
                    chosen_src = "wof" if lang == "en" else "english_fallback"
                elif loc_def and loc_def != "Unknown":
                    chosen_val = loc_def
                    actual_lang = "local"
                    chosen_src = "local_fallback"
                else:
                    # Fallback to any clean Latin-script sibling translation (e.g. French/Spanish/German authority name)
                    sib_val, sib_lang = None, None
                    for sib_lc in ("fr", "es", "de"):
                        sib_cands = by_sid_lang.get((sid, sib_lc), {})
                        for src in order:
                            if src in sib_cands:
                                sib_val, sib_lang = sib_cands[src][1], sib_lc
                                break
                        if sib_val:
                            break
                    if sib_val:
                        chosen_val = sib_val
                        actual_lang = sib_lang if lang != "en" else "en"
                        chosen_src = "local_fallback"
                    else:
                        chosen_val = "Unknown"
                        actual_lang = "en"
                        chosen_src = "english_fallback"
            elif chosen_tid and chosen_tid > 0:
                selected_ids.append((chosen_tid,))

            # Cross-verification & conflict audit across independent sources
            ver_cands = {
                src: val
                for src, (_, val) in cands_with_id.items()
                if source_meta.get(src, (99, False))[1]
            }
            norm_buckets: dict[str, int] = {}
            for val in ver_cands.values():
                nk = " ".join(val.strip().lower().split())
                norm_buckets[nk] = norm_buckets.get(nk, 0) + 1
            agree_count = max(norm_buckets.values(), default=0)
            is_verified = 1 if agree_count >= 2 else 0

            auth_vals = {
                " ".join(ver_cands[s].strip().lower().split())
                for s in ("cldr", "wikidata", "geonames", "osm")
                if s in ver_cands
            }
            has_conflict = 1 if (len(auth_vals) > 1 and level in ("adm0", "adm1", "adm2")) else 0
            cand_summary = json.dumps(ver_cands, ensure_ascii=False) if len(ver_cands) > 1 else None

            resolved_rows.append(
                (sid, lang, chosen_val, actual_lang, chosen_src, agree_count, is_verified, has_conflict, cand_summary)
            )

    conn.executemany("UPDATE translations SET is_selected = 1 WHERE id = ?", selected_ids)
    conn.executemany(
        """
        INSERT INTO resolved_names(
            stable_id, lang_code, final_name, actual_lang, chosen_source,
            agree_sources_count, is_verified, has_conflict, candidates_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        resolved_rows,
    )
    conn.commit()
    print(f"Resolved {len(resolved_rows):,} (entity, lang) pairs inside SQLite.", flush=True)


def export_runtime_packs(
    conn: sqlite3.Connection,
    output_dir: Path,
    switches: dict[str, bool] | None = None,
) -> None:
    """Export Scheme-1 hierarchical `<lang>.json` (WITHOUT `fallback_langs`), `entities_index.json`, `coverage_report.json`, `conflicts_report.json`, and `manifest.json`."""
    eff_switches = switches if switches is not None else resolve_source_switches()
    # Load entities & build hierarchy paths
    entities = {}
    for r in conn.execute("SELECT * FROM entities"):
        entities[r["stable_id"]] = dict(r)

    # Collect identifiers per entity (excluding ODbL `osm` provenance when `osm` switch is off)
    ident_map: dict[str, dict[str, Any]] = {}
    by_iso, by_wd, by_gn, by_code = {}, {}, {}, {}
    ident_sql = (
        "SELECT stable_id, id_type, id_value FROM entity_identifiers"
        if eff_switches.get("osm", False)
        else "SELECT stable_id, id_type, id_value FROM entity_identifiers WHERE COALESCE(provenance, '') != 'osm'"
    )
    for r in conn.execute(ident_sql):
        sid, itype, ival = r["stable_id"], r["id_type"], r["id_value"]
        m = ident_map.setdefault(sid, {})
        if itype in ("iso3166_1_a2", "iso3166_2"):
            m.setdefault("iso", ival)
            by_iso.setdefault(ival, sid)
        elif itype == "iso3166_1_a3":
            m.setdefault("iso3", ival)
        elif itype == "wd":
            m.setdefault("wd", ival)
            by_wd.setdefault(ival, sid)
        elif itype == "gn" and ival.isdigit():
            m.setdefault("gn", int(ival))
            by_gn.setdefault(ival, sid)
        else:
            ent = entities.get(sid) or {}
            if ent.get("code_scheme") and ent.get("local_code") and ent["code_scheme"] not in ("wof", "iso3166-1"):
                m["code_scheme"] = ent["code_scheme"]
                m["code"] = ent["local_code"]
                by_code.setdefault(f"{ent['code_scheme']}:{ent['local_code']}", sid)

    for sid, ent in entities.items():
        if ent.get("code_scheme") and ent.get("local_code") and ent["code_scheme"] not in ("wof", "iso3166-1"):
            m = ident_map.setdefault(sid, {})
            m["code_scheme"] = ent["code_scheme"]
            m["code"] = ent["local_code"]
            by_code.setdefault(f"{ent['code_scheme']}:{ent['local_code']}", sid)

    # Reconstruct parent -> country/province/city/district chains
    def get_chain(sid: str) -> tuple[str | None, str | None, str | None, str | None]:
        chain = {}
        cur = sid
        while cur and cur in entities:
            ent = entities[cur]
            chain[ent["level"]] = cur
            cur = ent["parent_id"]
        return chain.get("adm0"), chain.get("adm1"), chain.get("adm2"), chain.get("adm3"), chain.get("adm4")

    chains = [get_chain(sid) for sid, ent in entities.items() if ent["level"] == "adm4" or not conn.execute("SELECT 1 FROM entities WHERE parent_id = ?", (sid,)).fetchone()]

    def make_node(sid: str, label: str) -> dict:
        node = {"name": label}
        node.update(ident_map.get(sid, {}))
        return node

    languages = [r["lang_code"] for r in conn.execute("SELECT lang_code FROM languages ORDER BY rowid")]
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as temporary:
        staged = Path(temporary) / "packs"
        staged.mkdir()
        manifest = {"schema_version": 1, "identity_schema": 1, "languages": {}}
        coverage = {
            "total_entities": len(entities),
            "definition": "verified_count = entries where >=2 independent non-transliteration sources agree",
            "languages": {},
        }
        conflicts_report = {}

        for locale in languages:
            resolved = {}
            counts: dict[str, int] = {
                "override": 0, "cldr": 0, "wikidata": 0, "wikipedia": 0, "wikidata_sitelink": 0,
                "geonames": 0, "dr5hn": 0, "osm": 0, "wof": 0, "web_evidence": 0,
                "transliteration": 0, "english_fallback": 0, "local_fallback": 0,
            }
            verified_count = 0
            lang_conflicts = []
            for r in conn.execute(
                "SELECT stable_id, final_name, chosen_source, is_verified, has_conflict, candidates_json FROM resolved_names WHERE lang_code = ?",
                (locale,),
            ):
                sid = r["stable_id"]
                resolved[sid] = r["final_name"]
                src = r["chosen_source"]
                counts[src] = counts.get(src, 0) + 1
                verified_count += r["is_verified"]
                if r["has_conflict"] and r["candidates_json"]:
                    lang_conflicts.append({
                        "stable_id": sid,
                        "level": entities[sid]["level"],
                        "chosen": {"source": src, "value": r["final_name"]},
                        "candidates": json.loads(r["candidates_json"]),
                    })

            adm0_tree = {}
            for a0_id, a1_id, a2_id, a3_id, a4_id in chains:
                if not a0_id or a0_id not in resolved:
                    continue
                parent_node = adm0_tree.setdefault(a0_id, make_node(a0_id, resolved[a0_id]))
                parent_id = a0_id
                for lvl_key, nid in (("adm1", a1_id), ("adm2", a2_id), ("adm3", a3_id), ("adm4", a4_id)):
                    if nid and nid != parent_id and nid in resolved:
                        parent_node = parent_node.setdefault(lvl_key, {}).setdefault(nid, make_node(nid, resolved[nid]))
                        parent_id = nid

            # Clean Scheme-1 runtime pack WITHOUT fallback_langs
            pack = {
                "schema_version": 1,
                "identity_schema": 1,
                "lang": locale,
                "adm0": adm0_tree,
            }
            file = staged / f"{locale}.json"
            file.write_text(json.dumps(pack, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            raw = file.read_bytes()
            manifest["languages"][locale] = {
                "file": file.name,
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "entries_count": len(resolved),
            }
            coverage["languages"][locale] = {
                "entries_count": len(resolved),
                "verified_count": verified_count,
                **counts,
            }
            if lang_conflicts:
                conflicts_report[locale] = lang_conflicts

        idx_entities = {}
        for sid, ent in entities.items():
            rec = {"level": ent["level"], "parent_id": ent["parent_id"]}
            rec.update(ident_map.get(sid, {}))
            idx_entities[sid] = rec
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
        (staged / "entities_index.json").write_text(json.dumps(entities_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staged / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staged / "coverage_report.json").write_text(json.dumps(coverage, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        (staged / "conflicts_report.json").write_text(json.dumps(conflicts_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if output_dir.exists():
            shutil.rmtree(output_dir)
        os.rename(staged, output_dir)
    print(f"Exported {len(entities):,} entities across {len(languages)} languages from SQLite -> {output_dir}", flush=True)


def cmd_query(conn: sqlite3.Connection, args: argparse.Namespace) -> None:
    if args.id:
        sids = [args.id]
    elif args.iso:
        sids = [r["stable_id"] for r in conn.execute("SELECT stable_id FROM entity_identifiers WHERE id_type IN ('iso3166_1_a2','iso3166_2') AND id_value = ?", (args.iso.upper(),))]
    elif args.wd:
        sids = [r["stable_id"] for r in conn.execute("SELECT stable_id FROM entity_identifiers WHERE id_type = 'wd' AND id_value = ?", (args.wd,))]
    elif args.gn:
        sids = [r["stable_id"] for r in conn.execute("SELECT stable_id FROM entity_identifiers WHERE id_type = 'gn' AND id_value = ?", (str(args.gn),))]
    elif args.name:
        sids = [
            r["stable_id"]
            for r in conn.execute(
                "SELECT DISTINCT stable_id FROM resolved_names WHERE final_name LIKE ? LIMIT ?",
                (f"%{args.name}%", args.limit),
            )
        ]
    else:
        raise ValueError("Provide --id, --iso, --wd, --gn, or --name")

    out = []
    for sid in sids[: args.limit]:
        ent = conn.execute("SELECT * FROM entities WHERE stable_id = ?", (sid,)).fetchone()
        if not ent:
            continue
        idents = [
            {"type": r["id_type"], "value": r["id_value"], "provenance": r["provenance"]}
            for r in conn.execute("SELECT id_type, id_value, provenance FROM entity_identifiers WHERE stable_id = ?", (sid,))
        ]
        res = {
            r["lang_code"]: {
                "name": r["final_name"],
                "actual_lang": r["actual_lang"],
                "source": r["chosen_source"],
                "verified": bool(r["is_verified"]),
            }
            for r in conn.execute("SELECT lang_code, final_name, actual_lang, chosen_source, is_verified FROM resolved_names WHERE stable_id = ?", (sid,))
        }
        out.append({"entity": dict(ent), "identifiers": idents, "resolved": res})
    print(json.dumps(out, ensure_ascii=False, indent=2))


def purge_disabled_sources(conn: sqlite3.Connection, switches: dict[str, bool]) -> dict[str, int]:
    """Physically delete disabled ODbL source rows/tables from `terrabound_i18n.db`."""
    stats = {"deleted_translations": 0, "deleted_identifiers": 0, "dropped_dr5hn_places": 0}
    disabled = [src for src, enabled in switches.items() if not enabled]
    with conn:
        if disabled:
            ph = ",".join("?" for _ in disabled)
            cur = conn.execute(f"DELETE FROM translations WHERE source_code IN ({ph})", disabled)
            stats["deleted_translations"] = cur.rowcount
        if not switches.get("osm", False):
            cur_id = conn.execute("DELETE FROM entity_identifiers WHERE provenance = 'osm'")
            stats["deleted_identifiers"] = cur_id.rowcount
        if not switches.get("dr5hn", False):
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'dr5hn_places'"
            ).fetchone()
            if has_tbl:
                conn.execute("DROP TABLE dr5hn_places")
                stats["dropped_dr5hn_places"] = 1
    return stats


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    add_source_switch_args(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-import", help="Initialize DB, import Schema 1 GeoJSON, and optionally import existing JSON caches")
    p_init.add_argument("--input", type=Path, required=True, help="Schema 1 GeoJSON")
    p_init.add_argument("--import-caches-dir", type=Path, help="Optional directory containing data/i18n_work/*.json caches")

    sub.add_parser("resolve", help="Recompute resolved_names, verified status, and conflicts inside SQLite")
    sub.add_parser("purge-disabled", help="Physically delete disabled ODbL sources (osm/dr5hn) from SQLite and re-resolve")

    p_exp = sub.add_parser("export", help="Export runtime JSON packs (without fallback_langs) from SQLite")
    p_exp.add_argument("--output", type=Path, default=DEFAULT_EXPORT_DIR)

    p_ov = sub.add_parser("override", help="Set a manual override for (stable_id, lang)")
    p_ov.add_argument("--id", required=True)
    p_ov.add_argument("--lang", required=True)
    p_ov.add_argument("--value", required=True)
    p_ov.add_argument("--reason", default="manual review")
    p_ov.add_argument("--reviewer", default="user")

    p_q = sub.add_parser("query", help="Query SQLite database by ID, ISO, wd, gn, or name")
    p_q.add_argument("--id")
    p_q.add_argument("--iso")
    p_q.add_argument("--wd")
    p_q.add_argument("--gn")
    p_q.add_argument("--name")
    p_q.add_argument("--limit", type=int, default=10)

    args = parser.parse_args()
    conn = open_db(args.db)
    try:
        cfg, lang_rules = sync_config_to_db(conn, args.config)
        switches = resolve_source_switches(cfg, enable_osm=args.enable_osm, enable_dr5hn=args.enable_dr5hn)
        if args.command == "init-import":
            started = utc_now()
            cnt = import_geojson(conn, args.input, lang_rules)
            print(f"Imported {cnt:,} entities from {args.input} into {args.db}", flush=True)
            if args.import_caches_dir:
                import_existing_caches(conn, args.import_caches_dir, lang_rules, switches=switches)
            resolve_all(conn, switches=switches)
            conn.execute(
                "INSERT INTO pipeline_runs(stage, started_at, finished_at, details_json) VALUES ('init-import', ?, ?, ?)",
                (started, utc_now(), json.dumps({"entities": cnt, "source_switches": switches})),
            )
            conn.commit()
        elif args.command == "resolve":
            clean_stats = sanitize_existing_db(conn, lang_rules)
            if any(clean_stats.values()):
                print(f"Sanitized DB before resolve: {clean_stats}", flush=True)
            resolve_all(conn, switches=switches)
        elif args.command == "purge-disabled":
            p_stats = purge_disabled_sources(conn, switches)
            print(f"Purged disabled sources ({switches}): {p_stats}", flush=True)
            resolve_all(conn, switches=switches)
        elif args.command == "export":
            export_runtime_packs(conn, args.output, switches=switches)
        elif args.command == "override":
            conn.execute(
                """
                INSERT INTO manual_overrides(stable_id, lang_code, name_value, reason, reviewer, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(stable_id, lang_code) DO UPDATE SET
                    name_value = excluded.name_value,
                    reason = excluded.reason,
                    reviewer = excluded.reviewer,
                    updated_at = excluded.updated_at
                """,
                (args.id, args.lang, args.value, args.reason, args.reviewer, utc_now()),
            )
            conn.commit()
            resolve_all(conn, switches=switches)
        elif args.command == "query":
            cmd_query(conn, args)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
