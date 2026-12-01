#!/usr/bin/env python3
"""
TerraBound Zero-Hallucination Web Evidence i18n Enricher:
Recovers real, verifiable translations for entities missing from Wikidata/GeoNames
labels (e.g. districts listed only in province-level Wikipedia tables or bilingual
articles) WITHOUT inventing or machine-translating names.

Extraction Pipeline (Config-Driven via i18n/config.json):
  1. Province-level Wikipedia list/table batch mining (via Wikidata sitelinks +
     MediaWiki API, using native `variant=zh-cn` / `variant=zh-hk` — no OpenCC)
  2. Deterministic bilingual extractors:
     - Wikitext interlanguage templates: {{le}}, {{tsl}}, {{ill}}, {{link-en}}
     - Wikitext interlanguage links: [[:en:Title|Local]]
     - HTML <table> row-level bilingual cell alignment
     - Parenthetical bilingual pairs: Local (English) / Local（English）
  3. Optional per-entity MediaWiki full-text search fallback (--search-entities)
  4. Optional LLM extraction on free-text paragraphs (--enable-llm)
  5. Hard Programmatic Verification Gate:
     - `translation` MUST appear verbatim as a substring in the fetched page text
     - `matched_en` MUST co-occur in the same template/row/parenthetical/snippet
     - `require_non_ascii` enforced from config.json

Outputs: data/i18n_work/evidence_translations.json (resumable, auditable with URL & quote)
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from geojson_stream import features as geojson_features

if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

DEFAULT_CONFIG = ROOT / "i18n/config.json"
DEFAULT_CONCORDANCES = ROOT / "data/i18n_work/concordances_i18n.json"
DEFAULT_ENRICHMENT = ROOT / "data/i18n_work/concordance_enrichment.json"
DEFAULT_OUTPUT = ROOT / "data/i18n_work/evidence_translations.json"
WIKIDATA_API = "https://www.wikidata.org/w/api.php"
HEADERS = {
    "User-Agent": "TerraBound-Evidence-Enricher/0.1.0 (https://github.com/TerraGroups/TerraBound)",
    "Accept": "application/json",
}
PROXIES = {
    k: v
    for k, v in (
        ("http", os.environ.get("HTTP_PROXY")),
        ("https", os.environ.get("HTTPS_PROXY")),
    )
    if v
}

# Wikipedia host & native MediaWiki variant per TerraBound locale
_WIKI_SITE = {
    "zh": ("zh.wikipedia.org", "zhwiki", "zh-cn"),
    "zh-hk": ("zh.wikipedia.org", "zhwiki", "zh-hk"),
    "ja": ("ja.wikipedia.org", "jawiki", None),
    "ko": ("ko.wikipedia.org", "kowiki", None),
    "fr": ("fr.wikipedia.org", "frwiki", None),
    "es": ("es.wikipedia.org", "eswiki", None),
    "de": ("de.wikipedia.org", "dewiki", None),
    "ru": ("ru.wikipedia.org", "ruwiki", None),
    "ar": ("ar.wikipedia.org", "arwiki", None),
}

_ADMIN_LIST_KEYWORDS = {
    "zh": ("行政区划", "地方政府区域", "地方政府", "市镇", "区划", "郡", "县", "区列表"),
    "zh-hk": ("行政區劃", "地方政府區域", "地方政府", "市鎮", "區劃", "郡", "縣", "區列表"),
    "ja": ("行政区画", "基礎自治体", "自治体", "郡", "市町村"),
    "ko": ("행정 구역", "행정구역", "지방 정부", "지방자치단체", "시군구"),
    "fr": ("subdivisions", "communes", "districts", "comtés", "municipalités"),
    "es": ("subdivisiones", "municipios", "distritos", "condados"),
    "de": ("verwaltungsgliederung", "gemeinden", "bezirke", "landkreise"),
    "ru": ("административное деление", "районы", "округа", "муниципалитеты"),
    "ar": ("التقسيم الإداري", "مناطق", "بلديات", "محافظات"),
}

_ENGLISH_SUFFIXES = (
    " special administrative region",
    " local government area",
    " regional council",
    " shire council",
    " city council",
    " municipality",
    " metropolitan",
    " governorate",
    " prefecture",
    " department",
    " autonomous",
    " province",
    " district",
    " borough",
    " county",
    " parish",
    " region",
    " shire",
    " city",
    " town",
)

_NOISE_STRINGS = {
    "编辑", "編輯", "edit", "目录", "目錄", "坐标", "座標", "备注", "備註", "参考", "參考",
    "参见", "參見", "注释", "注釋", "来源", "來源", "官网", "官網", "人口", "面积", "面積",
}

# Precompiled Wikitext patterns
_RE_TPL_LE = re.compile(r"\{\{(?:le|link-en)\s*\|\s*([^|{}\n]+?)\s*\|\s*([^|{}\n]+?)(?:\|[^}]*)?\}\}", re.I)
_RE_TPL_TSL = re.compile(r"\{\{tsl\s*\|\s*en\s*\|\s*([^|{}\n]+?)\s*\|\s*([^|{}\n]+?)(?:\|[^}]*)?\}\}", re.I)
_RE_TPL_ILL = re.compile(r"\{\{ill\s*\|\s*([^|{}\n]+?)(?:\|[^}]*?\blt\s*=\s*([^|{}\n]+?))?(?:\|[^}]*)?\}\}", re.I)
_RE_INTERLINK = re.compile(r"\[\[:en:([^|\[\]\n]+?)\|([^\[\]\n]+?)\]\]", re.I)
_RE_PAREN_LOC_EN = re.compile(r"([^\n（）()\[\]|，,、。；;：:\s]{2,30}?)\s*[（(]\s*(?:''|<b>)?([A-Za-z][A-Za-z0-9\s\-'’.]{1,70}?)(?:''|</b>)?\s*[）)]")
_RE_PAREN_EN_LOC = re.compile(r"([A-Za-z][A-Za-z0-9\s\-'’.]{1,70}?)\s*[（(]\s*([^\n（）()\[\]|，,、。；;：:]{2,30}?)\s*[）)]")
_RE_CJK_CLAUSE_PREFIX = re.compile(r"^(?:.*?(?:位于|位於|包括|名为|名為|称为|稱為|如|以及|与|與|和|的|是)\s*)+")
_RE_REF_BRACKETS = re.compile(r"\[(?:\d+|注\s*\d+|註\s*\d+|[a-z])\]", re.I)


class _WikiHtmlExtractor(HTMLParser):
    """Extract clean table rows (list of cell strings) and plain text from Wikipedia HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[str]] = []
        self.text_parts: list[str] = []
        self._in_sup = 0
        self._in_style_script = 0
        self._in_row = False
        self._in_cell = False
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("style", "script"):
            self._in_style_script += 1
            return
        if t == "sup":
            self._in_sup += 1
            return
        if t == "tr":
            self._in_row = True
            self._cur_row = []
        elif t in ("td", "th") and self._in_row:
            self._in_cell = True
            self._cur_cell = []
        elif t == "br" and self._in_cell:
            self._cur_cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("style", "script") and self._in_style_script > 0:
            self._in_style_script -= 1
            return
        if t == "sup" and self._in_sup > 0:
            self._in_sup -= 1
            return
        if t in ("td", "th") and self._in_cell:
            self._in_cell = False
            cell_txt = " ".join("".join(self._cur_cell).split()).strip()
            self._cur_row.append(cell_txt)
        elif t == "tr" and self._in_row:
            self._in_row = False
            if any(self._cur_row):
                self.rows.append(self._cur_row)
        elif t in ("p", "li", "h1", "h2", "h3", "h4", "div"):
            self.text_parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_style_script or self._in_sup:
            return
        self.text_parts.append(data)
        if self._in_cell:
            self._cur_cell.append(data)

    def plain_text(self) -> str:
        return re.sub(r"[ \t]+", " ", "".join(self.text_parts))


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalize_en(text: str) -> list[str]:
    s = " ".join(str(text or "").strip().lower().split())
    if not s:
        return []
    out = [s]
    # Handle "City of Sydney" -> "sydney", "Shire of X" -> "x"
    for prefix in ("city of ", "shire of ", "municipality of ", "county of ", "town of "):
        if s.startswith(prefix) and len(s) > len(prefix):
            trimmed = s[len(prefix) :].strip()
            if trimmed not in out:
                out.append(trimmed)
    for suffix in _ENGLISH_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix):
            trimmed = s[: -len(suffix)].strip()
            if trimmed and trimmed not in out:
                out.append(trimmed)
    return out


def clean_translation_candidate(text: str) -> str:
    s = _RE_REF_BRACKETS.sub("", str(text or ""))
    s = s.strip(" \t\r\n|•·—–-:：;；,，[]「」『』'\"")
    # Only strip outer wrapping parentheses if the entire string is wrapped
    if (s.startswith("(") and s.endswith(")")) or (s.startswith("（") and s.endswith("）")):
        s = s[1:-1].strip()
    # Strip trailing parenthetical disambiguator or unclosed parenthesis
    s = re.sub(r"\s*[（(][^（）()]*[）)]?$", "", s).strip()
    s = " ".join(s.split())
    if s and not s.isascii() and any("\u4e00" <= ch <= "\u9fff" for ch in s):
        trimmed = _RE_CJK_CLAUSE_PREFIX.sub("", s).strip()
        if len(trimmed) >= 2:
            s = trimmed
    return s


_LANG_PREFIX_RE = re.compile(
    r"^(?:英语|英語|英文|日语|日語|韩语|韓語|法语|法語|德语|德語|俄语|俄語|西语|西語|阿语|阿語|english|japanese|korean|french|german|spanish|russian|arabic|англ\.?|الإنجليزية)\s*[：:]",
    re.I,
)


def is_valid_translation(
    cand: str,
    matched_en: str,
    page_text: str,
    require_non_ascii: bool,
) -> bool:
    if not cand or len(cand) < 2 or len(cand) > 60:
        return False
    if cand.lower() in _NOISE_STRINGS:
        return False
    if _LANG_PREFIX_RE.match(cand):
        return False
    if re.fullmatch(r"[\d\W_]+", cand) or re.match(r"^\d+(?:\.\d+)?\s", cand):
        return False
    if any(k in cand for k in ("存档备份", "存檔備份", "互联网档案馆", "互聯網檔案館")):
        return False
    if cand.lower() == matched_en.strip().lower() or matched_en.strip().lower() in cand.lower():
        return False
    if require_non_ascii and cand.isascii():
        return False
    # Hard anti-hallucination gate: translation MUST exist verbatim in fetched page text
    if cand not in page_text:
        return False
    return True


def fetch_wikidata_sitelinks(qids: list[str], site_keys: list[str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for i in range(0, len(qids), 50):
        batch = qids[i : i + 50]
        try:
            resp = requests.get(
                WIKIDATA_API,
                params={
                    "action": "wbgetentities",
                    "ids": "|".join(batch),
                    "props": "sitelinks|labels",
                    "languages": "en",
                    "sitefilter": "|".join(site_keys),
                    "format": "json",
                },
                headers=HEADERS,
                proxies=PROXIES,
                timeout=20,
            )
            if resp.status_code != 200:
                continue
            for qid, ent in resp.json().get("entities", {}).items():
                info: dict[str, str] = {}
                en_lbl = ent.get("labels", {}).get("en", {}).get("value")
                if en_lbl:
                    info["en_label"] = en_lbl
                for sk, sl in ent.get("sitelinks", {}).items():
                    if sl.get("title"):
                        info[sk] = sl["title"]
                if info:
                    out[qid] = info
        except Exception:
            pass
        time.sleep(0.1)
    return out


class WikiClient:
    def __init__(self, host: str, variant: str | None = None) -> None:
        self.host = host
        self.variant = variant
        self.api_url = f"https://{host}/w/api.php"
        self._lock = threading.Lock()
        self._local = threading.local()
        self.page_cache: dict[str, dict[str, Any] | None] = {}
        self.search_cache: dict[tuple[str, int], list[str]] = {}
        self.wikitext_cache: dict[str, str] = {}

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        if sess is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            sess.headers.update(HEADERS)
            if PROXIES:
                sess.proxies.update(PROXIES)
            self._local.session = sess
        return sess

    def search_titles(self, query: str, limit: int = 5) -> list[str]:
        key = (query, limit)
        with self._lock:
            if key in self.search_cache:
                return self.search_cache[key]
        try:
            resp = self._session().get(
                self.api_url,
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": limit,
                    "format": "json",
                },
                timeout=20,
            )
            titles = (
                [hit["title"] for hit in resp.json().get("query", {}).get("search", []) if hit.get("title")]
                if resp.status_code == 200
                else []
            )
        except Exception:
            titles = []
        with self._lock:
            self.search_cache[key] = titles
        return titles

    def fetch_page(self, title: str) -> dict[str, Any] | None:
        cache_key = f"{title}::{self.variant or ''}"
        with self._lock:
            if cache_key in self.page_cache:
                return self.page_cache[cache_key]
        try:
            sess = self._session()
            parse_params: dict[str, Any] = {
                "action": "parse",
                "page": title,
                "prop": "text|links|revid",
                "redirects": 1,
                "format": "json",
            }
            if self.variant:
                parse_params["variant"] = self.variant
            r_html = sess.get(self.api_url, params=parse_params, timeout=25)
            if r_html.status_code != 200:
                with self._lock:
                    self.page_cache[cache_key] = None
                return None
            parsed = r_html.json().get("parse")
            if not parsed:
                with self._lock:
                    self.page_cache[cache_key] = None
                return None
            resolved_title = parsed.get("title", title)
            revid = parsed.get("revid")
            html_str = (parsed.get("text") or {}).get("*", "")
            links = [lnk.get("*", "") for lnk in parsed.get("links", []) if lnk.get("*", "")]

            with self._lock:
                wikitext = self.wikitext_cache.get(resolved_title)
            if wikitext is None:
                wikitext = ""
                r_wt = sess.get(
                    self.api_url,
                    params={
                        "action": "query",
                        "titles": resolved_title,
                        "prop": "revisions",
                        "rvprop": "content",
                        "rvslots": "main",
                        "format": "json",
                    },
                    timeout=25,
                )
                if r_wt.status_code == 200:
                    pages = r_wt.json().get("query", {}).get("pages", {})
                    for p in pages.values():
                        revs = p.get("revisions", [])
                        if revs:
                            wikitext = revs[0].get("slots", {}).get("main", {}).get("*", "")
                            break
                with self._lock:
                    self.wikitext_cache[resolved_title] = wikitext

            extractor = _WikiHtmlExtractor()
            extractor.feed(html_str)
            plain_text = extractor.plain_text()
            url = f"https://{self.host}/wiki/{quote(resolved_title.replace(' ', '_'))}"
            if revid:
                url += f"?oldid={revid}"

            bundle = {
                "title": resolved_title,
                "url": url,
                "revid": revid,
                "wikitext": wikitext,
                "rows": extractor.rows,
                "plain_text": plain_text,
                "links": links,
            }
            with self._lock:
                self.page_cache[cache_key] = bundle
            return bundle
        except Exception:
            with self._lock:
                self.page_cache[cache_key] = None
            return None


def extract_bilingual_pairs_from_page(
    page: dict[str, Any],
    require_non_ascii: bool,
) -> dict[str, list[tuple[str, str, str, str]]]:
    """
    Index normalized English names -> list of (translation, matched_en, method, quote)
    found deterministically inside `page`.
    """
    index: dict[str, list[tuple[str, str, str, str]]] = {}
    plain_text = page["plain_text"]
    wikitext = page["wikitext"]

    def add_pair(raw_local: str, raw_en: str, method: str, quote_str: str) -> None:
        loc = clean_translation_candidate(raw_local)
        en = " ".join(str(raw_en or "").strip().split())
        if not en or not is_valid_translation(loc, en, plain_text, require_non_ascii):
            return
        for norm in normalize_en(en):
            index.setdefault(norm, []).append((loc, en, method, quote_str[:240]))

    # Mode 1 & 2: Wikitext interlanguage templates & links
    for m in _RE_TPL_LE.finditer(wikitext):
        add_pair(m.group(1), m.group(2), "wikitext_le_template", m.group(0))
    for m in _RE_TPL_TSL.finditer(wikitext):
        add_pair(m.group(2), m.group(1), "wikitext_tsl_template", m.group(0))
    for m in _RE_TPL_ILL.finditer(wikitext):
        if m.group(2):
            add_pair(m.group(2), m.group(1), "wikitext_ill_template", m.group(0))
    for m in _RE_INTERLINK.finditer(wikitext):
        add_pair(m.group(2), m.group(1), "wikitext_interlink", m.group(0))

    # Mode 3: HTML <table> bilingual row alignment
    for row in page["rows"]:
        if len(row) < 2:
            continue
        en_cells = []
        for c in row:
            c_en = re.sub(r"[（(]\s*(?:英语|英語|英文|english|англ\.?)\s*[：:].*?[）)]", "", c, flags=re.I).strip()
            if c_en and c_en.isascii() and any(ch.isalpha() for ch in c_en) and len(c_en) <= 75:
                en_cells.append((c, c_en))
        if not en_cells:
            continue
        en_raw_set = {raw for raw, _ in en_cells}
        loc_cells = [
            c
            for c in row
            if c not in en_raw_set
            and (not require_non_ascii or not c.isascii())
            and any(ch.isalpha() for ch in c)
            and len(c) <= 60
        ]
        if not loc_cells:
            continue
        row_quote = " | ".join(row[:6])
        for _, en_cell in en_cells:
            for loc_cell in loc_cells:
                # If loc_cell itself is "译名（English）", split it
                loc_clean = re.sub(r"[（(][^（）()]*[A-Za-z]{2,}[^（）()]*[）)]", "", loc_cell).strip()
                add_pair(loc_clean or loc_cell, en_cell, "wiki_table_row", row_quote)

    # Mode 4: Bilingual parentheses in plain text
    for m in _RE_PAREN_LOC_EN.finditer(plain_text):
        add_pair(m.group(1), m.group(2), "bilingual_parens", m.group(0))
    for m in _RE_PAREN_EN_LOC.finditer(plain_text):
        add_pair(m.group(2), m.group(1), "bilingual_parens", m.group(0))

    # Sort each bucket by extraction method reliability
    _method_rank = {
        "wikitext_le_template": 0,
        "wikitext_tsl_template": 0,
        "wikitext_ill_template": 0,
        "wikitext_interlink": 0,
        "wiki_table_row": 1,
        "bilingual_parens": 2,
    }
    for norm, items in index.items():
        items.sort(key=lambda item: _method_rank.get(item[2], 9))
    return index


def llm_extract_from_snippet(
    entity_en_names: list[str],
    province_name: str,
    country_name: str,
    target_lang: str,
    page: dict[str, Any],
    require_non_ascii: bool,
    llm_cfg: dict[str, str],
) -> tuple[str, str, str] | None:
    """
    Optional Mode 5: Extract a real translation from paragraphs containing the English name.
    Programmatically rejects any answer not verbatim present in the fetched page text.
    """
    plain = page["plain_text"]
    matched_para = ""
    matched_en = ""
    for en_cand in entity_en_names:
        for line in plain.splitlines():
            if en_cand.lower() in line.lower() and len(line.strip()) >= len(en_cand):
                matched_para = line.strip()[:1200]
                matched_en = en_cand
                break
        if matched_para:
            break
    if not matched_para:
        return None

    prompt = (
        f"You are extracting an existing {target_lang} translation from the following Wikipedia excerpt.\n"
        f"Target administrative unit: {matched_en} (in {province_name}, {country_name}).\n"
        f"STRICT RULES:\n"
        f"1. ONLY extract a translation that literally appears in the excerpt below.\n"
        f"2. If no {target_lang} translation for {matched_en} appears in the excerpt, return {{\"found\": false}}.\n"
        f"3. NEVER invent, guess, or transliterate a name.\n"
        f'Return JSON only: {{"found": true/false, "translation": "...", "quote": "..."}}\n\n'
        f"Excerpt:\n{matched_para}"
    )
    try:
        resp = requests.post(
            f"{llm_cfg['base_url'].rstrip('/')}/chat/completions",
            headers={
                "Authorization": f"Bearer {llm_cfg['api_key']}",
                "Content-Type": "application/json",
            },
            json={
                "model": llm_cfg["model"],
                "messages": [{"role": "user", "content": prompt}],
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            },
            proxies=PROXIES,
            timeout=30,
        )
        if resp.status_code != 200:
            return None
        content = resp.json()["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        if not parsed.get("found"):
            return None
        trans = clean_translation_candidate(parsed.get("translation", ""))
        quote_str = str(parsed.get("quote", "")).strip()
        if not is_valid_translation(trans, matched_en, plain, require_non_ascii):
            return None
        if matched_en.lower() not in matched_para.lower():
            return None
        return trans, matched_en, quote_str or matched_para[:200]
    except Exception:
        return None


def collect_pending_entities(
    input_path: Path,
    concordances_db: dict,
    enrichment_db: dict,
    target_langs: list[str],
    lang_rules: dict[str, dict],
    countries_filter: set[str] | None,
) -> tuple[dict[str, dict], dict[str, dict]]:
    """Collect entities that currently fall back to English for at least one target language."""
    # Deferred import to reuse exact resolution rules
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from i18n_builder import resolve_entity_name

    entities: dict[str, dict] = {}
    provinces: dict[str, dict] = {}
    for feat in geojson_features(input_path):
        props = feat.get("properties") or {}
        c_obj = props.get("adm0") or {}
        c_code = str(c_obj.get("code", "")).upper().strip()
        if countries_filter and c_code not in countries_filter:
            continue
        p_obj = props.get("adm1") or {}
        p_sid = p_obj.get("stable_id") if isinstance(p_obj, dict) else None

        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            unit = props.get(level)
            if not unit:
                continue
            sid = unit["stable_id"]
            if sid in entities:
                continue
            names = dict(unit.get("names") or unit.get("name") or {})
            conc = dict(unit.get("concordances") or {})
            if sid == props.get("stable_id"):
                if props.get("names"):
                    names = dict(props["names"])
                if props.get("concordances"):
                    conc = dict(props["concordances"])
            enr = enrichment_db.get(sid) or {}
            if not conc.get("wd") and enr.get("wd"):
                conc["wd"] = enr["wd"]
            if not conc.get("gn") and enr.get("gn"):
                conc["gn"] = enr["gn"]
            en_fallback = str(names.get("en") or (unit.get("name") or {}).get("en") or "").strip()
            local_name = str(names.get("local") or (unit.get("name") or {}).get("local") or "").strip()
            wd_id = conc.get("wd") if isinstance(conc.get("wd"), str) and conc.get("wd", "").startswith("Q") else None

            missing_langs = []
            for lang in target_langs:
                rules = lang_rules.get(lang, {})
                _, _, src = resolve_entity_name(
                    names,
                    conc,
                    lang,
                    en_fallback,
                    local_name,
                    concordances_db,
                    identity=sid,
                    source_priority=rules.get("source_priority"),
                    require_non_ascii=bool(rules.get("require_non_ascii", False)),
                )
                if src in ("english_fallback", "local_fallback"):
                    missing_langs.append(lang)

            en_candidates = []
            for cand in (
                en_fallback,
                (concordances_db.get(wd_id or "", {}).get("en") or {}).get("value") if isinstance(concordances_db.get(wd_id or "", {}).get("en"), dict) else None,
                local_name if local_name.isascii() else None,
            ):
                if cand and str(cand).strip() and str(cand).strip() not in en_candidates:
                    en_candidates.append(str(cand).strip())

            rec = {
                "stable_id": sid,
                "level": level,
                "country": c_code,
                "country_en": (c_obj.get("name") or {}).get("en") or c_code,
                "province_sid": p_sid,
                "wd": wd_id,
                "en_names": en_candidates,
                "missing_langs": missing_langs,
            }
            if level == "adm1":
                provinces[sid] = rec
            if missing_langs and en_candidates:
                entities[sid] = rec
    return entities, provinces


def run_enrichment(args: argparse.Namespace) -> None:
    cfg = json.loads(args.config.read_text(encoding="utf-8"))
    default_priority = cfg.get("default_source_priority", ["cldr", "wikidata", "geonames", "wof", "web_evidence"])
    lang_rules: dict[str, dict] = {}
    all_langs: list[str] = []
    for item in cfg.get("languages", []):
        code = item["code"]
        all_langs.append(code)
        lang_rules[code] = {
            "require_non_ascii": bool(item.get("require_non_ascii", False)),
            "source_priority": list(item.get("source_priority", default_priority)),
        }

    target_langs = [l.strip() for l in args.langs.split(",") if l.strip()] if args.langs else [l for l in all_langs if l != "en"]
    countries_filter = {c.strip().upper() for c in args.countries.split(",") if c.strip()} if args.countries else None

    concordances_db = json.loads(args.concordances.read_text(encoding="utf-8")) if args.concordances.is_file() else {}
    enrichment_db = json.loads(args.enrichment.read_text(encoding="utf-8")) if args.enrichment.is_file() else {}
    evidence_db: dict[str, dict[str, dict]] = (
        json.loads(args.output.read_text(encoding="utf-8")) if args.output.is_file() else {}
    )

    print(f"Collecting entities needing evidence enrichment from {args.input}...")
    entities, provinces = collect_pending_entities(
        args.input, concordances_db, enrichment_db, target_langs, lang_rules, countries_filter
    )
    print(f"Found {len(entities):,} entities missing >=1 target language across {len(provinces):,} provinces.")

    # Fetch enwiki + target wiki sitelinks for provinces and pending entities with wd:id
    needed_sitelink_qids = sorted(
        {p["wd"] for p in provinces.values() if p.get("wd")}
        | {e["wd"] for e in entities.values() if e.get("wd")}
    )
    site_keys = sorted({"enwiki"} | {_WIKI_SITE[l][1] for l in target_langs if l in _WIKI_SITE})
    print(f"Fetching Wikidata sitelinks for {len(needed_sitelink_qids):,} QIDs...")
    sitelinks = fetch_wikidata_sitelinks(needed_sitelink_qids, site_keys)
    for ent in entities.values():
        sl = sitelinks.get(ent["wd"] or "", {})
        for k in ("enwiki", "en_label"):
            if sl.get(k) and sl[k] not in ent["en_names"]:
                ent["en_names"].append(sl[k])

    llm_cfg = None
    if args.enable_llm:
        api_key = args.llm_api_key or os.environ.get("LLM_API_KEY") or os.environ.get("OPENAI_API_KEY")
        base_url = args.llm_base_url or os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1")
        model = args.llm_model or os.environ.get("LLM_MODEL", "gpt-4o-mini")
        if not api_key:
            raise ValueError("--enable-llm requires --llm-api-key or LLM_API_KEY/OPENAI_API_KEY env var")
        llm_cfg = {"api_key": api_key, "base_url": base_url, "model": model}

    # Share wikitext/search caches per Wikipedia host across variants (e.g. zh / zh-hk)
    host_shared_wikitext: dict[str, dict[str, str]] = {}
    host_shared_search: dict[str, dict[tuple[str, int], list[str]]] = {}

    total_recovered = 0
    for lang in target_langs:
        if lang not in _WIKI_SITE:
            continue
        host, site_key, variant = _WIKI_SITE[lang]
        req_non_ascii = bool(lang_rules[lang].get("require_non_ascii", False))
        client = WikiClient(host, variant=variant)
        client.wikitext_cache = host_shared_wikitext.setdefault(host, {})
        client.search_cache = host_shared_search.setdefault(host, {})
        keywords = _ADMIN_LIST_KEYWORDS.get(lang, ("administrative",))

        pending_for_lang = [
            e for e in entities.values()
            if lang in e["missing_langs"] and lang not in evidence_db.get(e["stable_id"], {})
        ]
        if not pending_for_lang:
            continue

        by_prov: dict[str, list[dict]] = {}
        for e in pending_for_lang:
            by_prov.setdefault(e["province_sid"] or f"COUNTRY_{e['country']}", []).append(e)

        print(
            f"[{lang}] Processing {len(pending_for_lang):,} pending entities across {len(by_prov):,} province groups (workers={args.workers})...",
            flush=True,
        )

        def process_province(prov_sid: str, group: list[dict]) -> list[tuple[str, dict]]:
            prov_rec = provinces.get(prov_sid)
            prov_wd = prov_rec["wd"] if prov_rec else None
            prov_sl = sitelinks.get(prov_wd or "", {})
            prov_wiki_title = prov_sl.get(site_key)

            candidate_titles: list[str] = []
            if prov_wiki_title:
                candidate_titles.append(prov_wiki_title)
                prov_page = client.fetch_page(prov_wiki_title)
                if prov_page:
                    for lnk in prov_page["links"]:
                        if any(kw.lower() in lnk.lower() for kw in keywords) and lnk not in candidate_titles:
                            candidate_titles.append(lnk)
                for kw in keywords[:3]:
                    for t in client.search_titles(f"{prov_wiki_title} {kw}", limit=3):
                        if t not in candidate_titles:
                            candidate_titles.append(t)

            candidate_titles = candidate_titles[:8]
            merged_pages: list[tuple[dict[str, Any], dict]] = []
            for title in candidate_titles:
                page = client.fetch_page(title)
                if page:
                    idx = extract_bilingual_pairs_from_page(page, req_non_ascii)
                    merged_pages.append((page, idx))

            found_records: list[tuple[str, dict]] = []
            unmatched_in_group: list[dict] = []
            for ent in group:
                hit = None
                for en_cand in ent["en_names"]:
                    for norm in normalize_en(en_cand):
                        for page, idx in merged_pages:
                            if norm in idx:
                                trans, matched_en, method, quote_str = idx[norm][0]
                                hit = (trans, matched_en, method, quote_str, page)
                                break
                        if hit:
                            break
                    if hit:
                        break

                if not hit and llm_cfg and merged_pages:
                    prov_label = prov_wiki_title or (prov_rec["en_names"][0] if prov_rec and prov_rec["en_names"] else "")
                    for page, _ in merged_pages[:2]:
                        res = llm_extract_from_snippet(
                            ent["en_names"], prov_label, ent["country_en"], lang, page, req_non_ascii, llm_cfg
                        )
                        if res:
                            trans, matched_en, quote_str = res
                            hit = (trans, matched_en, "llm_verified_snippet", quote_str, page)
                            break

                if hit:
                    trans, matched_en, method, quote_str, page = hit
                    found_records.append((
                        ent["stable_id"],
                        {
                            "value": trans,
                            "source": "web_evidence",
                            "evidence_url": page["url"],
                            "evidence_title": page["title"],
                            "extract_method": method,
                            "matched_en": matched_en,
                            "evidence_quote": quote_str,
                            "verified_substring": True,
                        },
                    ))
                else:
                    unmatched_in_group.append(ent)

            if args.search_entities and unmatched_in_group:
                for ent in unmatched_in_group[: args.max_entity_searches]:
                    q = f'"{ent["en_names"][0]}"'
                    for title in client.search_titles(q, limit=2):
                        page = client.fetch_page(title)
                        if not page:
                            continue
                        idx = extract_bilingual_pairs_from_page(page, req_non_ascii)
                        found_item = None
                        for en_cand in ent["en_names"]:
                            for norm in normalize_en(en_cand):
                                if norm in idx:
                                    trans, matched_en, method, quote_str = idx[norm][0]
                                    found_item = (trans, matched_en, f"search_{method}", quote_str, page)
                                    break
                            if found_item:
                                break
                        if found_item:
                            trans, matched_en, method, quote_str, page = found_item
                            found_records.append((
                                ent["stable_id"],
                                {
                                    "value": trans,
                                    "source": "web_evidence",
                                    "evidence_url": page["url"],
                                    "evidence_title": page["title"],
                                    "extract_method": method,
                                    "matched_en": matched_en,
                                    "evidence_quote": quote_str,
                                    "verified_substring": True,
                                },
                            ))
                            break
            return found_records

        lang_hits = 0
        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as executor:
            futures = {
                executor.submit(process_province, prov_sid, group): prov_sid
                for prov_sid, group in by_prov.items()
            }
            for prov_idx, future in enumerate(as_completed(futures), 1):
                for sid, rec in future.result():
                    evidence_db.setdefault(sid, {})[lang] = rec
                    lang_hits += 1
                    total_recovered += 1
                if prov_idx % 25 == 0:
                    save_json_atomic(args.output, evidence_db)
                    print(f"  [{lang}] Progress {prov_idx}/{len(by_prov)} provinces, recovered={lang_hits}", flush=True)

        save_json_atomic(args.output, evidence_db)
        print(f"[{lang}] Finished: recovered {lang_hits:,} verified evidence translations.", flush=True)

    save_json_atomic(args.output, evidence_db)
    print(f"Total verified evidence translations added this run: {total_recovered:,} -> {args.output}", flush=True)
    if getattr(args, "db", None) and args.db.is_file():
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from db_manager import open_db, sync_config_to_db, upsert_translation, utc_now

        conn = open_db(args.db)
        try:
            _, lang_rules_db = sync_config_to_db(conn, args.config)
            now = utc_now()
            db_rows = 0
            for sid, langs in evidence_db.items():
                if not isinstance(langs, dict) or not conn.execute("SELECT 1 FROM entities WHERE stable_id = ?", (sid,)).fetchone():
                    continue
                for lc, rec in langs.items():
                    if lc in lang_rules_db and isinstance(rec, dict) and rec.get("value"):
                        upsert_translation(
                            conn, sid, lc, "web_evidence", rec["value"], lang_rules_db, now,
                            evidence_url=rec.get("evidence_url"),
                            evidence_quote=rec.get("evidence_quote"),
                            raw_tag=rec.get("extract_method"),
                        )
                        db_rows += 1
            conn.commit()
            print(f"[DB] Upserted {db_rows:,} web evidence translations into {args.db}", flush=True)
        finally:
            conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db")
    parser.add_argument("--input", type=Path, required=True, help="Schema 1 GeoJSON")
    parser.add_argument("--concordances", type=Path, default=DEFAULT_CONCORDANCES)
    parser.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--countries", help="Comma-separated ISO2 country filter (e.g. AU,US,MX)")
    parser.add_argument("--langs", help="Comma-separated target language codes (default: all non-en)")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent province worker threads")
    parser.add_argument("--search-entities", action="store_true", help="Enable per-entity Wikipedia search fallback")
    parser.add_argument("--max-entity-searches", type=int, default=50, help="Max per-entity searches per province")
    parser.add_argument("--enable-llm", action="store_true", help="Enable LLM extraction on free-text snippets")
    parser.add_argument("--llm-base-url", help="OpenAI-compatible base URL")
    parser.add_argument("--llm-api-key", help="LLM API key (or LLM_API_KEY env)")
    parser.add_argument("--llm-model", help="LLM model name")
    args = parser.parse_args()
    run_enrichment(args)


if __name__ == "__main__":
    main()
