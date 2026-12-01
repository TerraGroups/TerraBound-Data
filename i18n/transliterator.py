#!/usr/bin/env python3
"""
TerraBound Deterministic Linguistic Transliteration Engine (Scheme 3):
Generates reproducible, traceable standard phonetic transliterations ONLY for
(entity, lang) pairs that missed all authoritative sources (CLDR, Wikidata,
Wikidata Sitelinks, GeoNames, OSM, WOF, Web Evidence).

Every generated entry is stored in `data/i18n_work/transliterations_i18n.json` with:
  - `source`: "transliteration"
  - `rule`: exact deterministic rule identifier
  - `input`: exact source string used
and is strictly separated from verified/authoritative sources in `coverage_report.json`.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import unicodedata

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
DEFAULT_EVIDENCE = ROOT / "data/i18n_work/evidence_translations.json"
DEFAULT_OSM = ROOT / "data/i18n_work/osm_i18n.json"
DEFAULT_OUTPUT = ROOT / "data/i18n_work/transliterations_i18n.json"

try:
    import opencc as _opencc_mod
    _OPENCC_T2S = _opencc_mod.OpenCC("t2s")
    _OPENCC_S2T = _opencc_mod.OpenCC("s2t")
    _OPENCC_S2HK = _opencc_mod.OpenCC("s2hk")
except Exception:
    _OPENCC_T2S = None
    _OPENCC_S2T = None
    _OPENCC_S2HK = None

# Mainland standard toponyms whose character `乾` (qián) must NOT be converted to `干` (gān) by OpenCC t2s
_ZH_T2S_PROTECTED_TERMS: tuple[tuple[str, str], ...] = (
    ("乾安", "\ue001"),
    ("乾县", "\ue002"),
    ("乾縣", "\ue002"),
    ("乾州", "\ue003"),
)
_ZH_T2S_RESTORE_TERMS: tuple[tuple[str, str], ...] = (
    ("\ue001", "乾安"),
    ("\ue002", "乾县"),
    ("\ue003", "乾州"),
)


def normalize_zh_simplified(text: str) -> str:
    """Convert Traditional Chinese to Simplified Chinese while preserving Mainland proper-noun `乾` toponyms."""
    s = str(text or "")
    if not s or _OPENCC_T2S is None or s.isascii():
        return s
    for orig, token in _ZH_T2S_PROTECTED_TERMS:
        if orig in s:
            s = s.replace(orig, token)
    s = _OPENCC_T2S.convert(s)
    for token, restored in _ZH_T2S_RESTORE_TERMS:
        if token in s:
            s = s.replace(token, restored)
    return s


def normalize_zhhk_traditional(text: str) -> str:
    """Convert Simplified Chinese leaks to Hong Kong Traditional Chinese while preserving existing Traditional forms."""
    s = str(text or "")
    if not s or _OPENCC_S2HK is None or _OPENCC_T2S is None or _OPENCC_S2T is None or s.isascii():
        return s
    # Convert when string contains Simplified characters (i.e. t2s makes no change, or specific chars simplify)
    if _OPENCC_T2S.convert(s) == s and _OPENCC_S2T.convert(s) != s:
        return _OPENCC_S2HK.convert(s)
    out = []
    changed = False
    for ch in s:
        if "\u4e00" <= ch <= "\u9fff" and _OPENCC_T2S.convert(ch) == ch and _OPENCC_S2T.convert(ch) != ch:
            out.append(_OPENCC_S2HK.convert(ch))
            changed = True
        else:
            out.append(ch)
    return "".join(out) if changed else s


# Standard administrative suffixes (longest first)
_SUFFIX_TRANSLATIONS: list[tuple[str, dict[str, str]]] = [
    ("special administrative region", {"zh": "特别行政区", "ja": "特別行政区", "ko": "특별행정구", "ru": "САР", "ar": "منطقة إدارية خاصة"}),
    ("divisional secretariat", {"zh": "分区秘书处", "ja": "郡書記局", "ko": "구서기국", "ru": "дивизионный секретариат", "ar": "أمانة القسم"}),
    ("autonomous prefecture", {"zh": "自治州", "ja": "自治州", "ko": "자치주", "ru": "автономный округ", "ar": "ولاية ذاتية الحكم"}),
    ("autonomous region", {"zh": "自治区", "ja": "自治区", "ko": "자치구", "ru": "автономный район", "ar": "منطقة ذاتية الحكم"}),
    ("autonomous county", {"zh": "自治县", "ja": "自治県", "ko": "자치현", "ru": "автономный уезд", "ar": "مقاطعة ذاتية الحكم"}),
    ("municipal district", {"zh": "市政区", "ja": "市制地区", "ko": "시정구", "ru": "муниципальный округ", "ar": "منطقة بلدية"}),
    ("regional district", {"zh": "地区", "ja": "地域", "ko": "지역구", "ru": "региональный округ", "ar": "منطقة إقليمية"}),
    ("district council", {"zh": "区议会", "ja": "地区評議会", "ko": "구의회", "ru": "окружной совет", "ar": "مجلس المنطقة"}),
    ("regional council", {"zh": "地区议会", "ja": "地域評議会", "ko": "지역의회", "ru": "региональный совет", "ar": "مجلس إقليمي"}),
    ("constituency", {"zh": "选区", "ja": "選挙区", "ko": "선거구", "ru": "избирательный округ", "ar": "دائرة انتخابية"}),
    ("municipality", {"zh": "市", "ja": "市", "ko": "시", "ru": "муниципалитет", "ar": "بلدية"}),
    ("urban okrug", {"zh": "城市区", "ja": "都市管区", "ko": "도시관구", "ru": "городской округ", "ar": "منطقة حضرية"}),
    ("governorate", {"zh": "省", "ja": "県", "ko": "주", "ru": "губернаторство", "ar": "محافظة"}),
    ("subdistrict", {"zh": "分区", "ja": "副郡", "ko": "하위구", "ru": "подрайон", "ar": "منطقة فرعية"}),
    ("prefecture", {"zh": "州", "ja": "県", "ko": "현", "ru": "префектура", "ar": "ولاية"}),
    ("department", {"zh": "省", "ja": "県", "ko": "주", "ru": "департамент", "ar": "إقليم"}),
    ("subregion", {"zh": "分区", "ja": "亜地域", "ko": "하위지역", "ru": "субрегион", "ar": "منطقة فرعية"}),
    ("province", {"zh": "省", "ja": "州", "ko": "주", "ru": "провинция", "ar": "مقاطعة"}),
    ("district", {"zh": "区", "ja": "区", "ko": "구", "ru": "район", "ar": "منطقة"}),
    ("township", {"zh": "乡", "ja": "郡区", "ko": "타운십", "ru": "тауншип", "ar": "بلدة"}),
    ("borough", {"zh": "区", "ja": "区", "ko": "구", "ru": "боро", "ar": "حي"}),
    ("partido", {"zh": "县", "ja": "パルティード", "ko": "파르티도", "ru": "партидо", "ar": "بارتيدو"}),
    ("county", {"zh": "县", "ja": "郡", "ko": "군", "ru": "округ", "ar": "مقاطعة"}),
    ("parish", {"zh": "堂区", "ja": "教区", "ko": "교구", "ru": "приход", "ar": "أبرشية"}),
    ("region", {"zh": "区", "ja": "地方", "ko": "지방", "ru": "регион", "ar": "منطقة"}),
    ("okrug", {"zh": "区", "ja": "管区", "ko": "관구", "ru": "округ", "ar": "منطقة"}),
    ("raion", {"zh": "区", "ja": "地区", "ko": "라이온", "ru": "район", "ar": "رايون"}),
    ("shire", {"zh": "郡", "ja": "シャイア", "ko": "샤이어", "ru": "графство", "ar": "شاير"}),
    ("gewog", {"zh": "格窝", "ja": "ゲウォグ", "ko": "게옥", "ru": "гевог", "ar": "جيوغ"}),
    ("state", {"zh": "州", "ja": "州", "ko": "주", "ru": "штат", "ar": "ولاية"}),
    ("city", {"zh": "市", "ja": "市", "ko": "시", "ru": "город", "ar": "مدينة"}),
    ("town", {"zh": "镇", "ja": "町", "ko": "읍", "ru": "город", "ar": "بلدة"}),
    ("zone", {"zh": "区", "ja": "ゾーン", "ko": "지구", "ru": "зона", "ar": "منطقة"}),
]

_ZH_SUFFIX_TO_TARGET: list[tuple[str, dict[str, str]]] = [
    ("特别行政区", {"en": "SAR", "ja": "特別行政区", "ko": "특별행정구", "ru": "САР", "ar": "منطقة إدارية خاصة", "fr": "RAS", "es": "RAE", "de": "Sonderverwaltungszone"}),
    ("自治区", {"en": "Autonomous Region", "ja": "自治区", "ko": "자치구", "ru": "автономный район", "ar": "منطقة ذاتية الحكم", "fr": "région autonome", "es": "región autónoma", "de": "autonomes Gebiet"}),
    ("自治州", {"en": "Autonomous Prefecture", "ja": "自治州", "ko": "자치주", "ru": "автономный округ", "ar": "ولاية ذاتية الحكم", "fr": "préfecture autonome", "es": "prefectura autónoma", "de": "autonomer Bezirk"}),
    ("自治县", {"en": "Autonomous County", "ja": "自治県", "ko": "자치현", "ru": "автономный уезд", "ar": "مقاطعة ذاتية الحكم", "fr": "xian autonome", "es": "condado autónomo", "de": "autonomer Kreis"}),
    ("自治旗", {"en": "Autonomous Banner", "ja": "自治旗", "ko": "자치기", "ru": "автономный хошун", "ar": "راية ذاتية الحكم", "fr": "bannière autonome", "es": "bandera autónoma", "de": "autonomes Banner"}),
    ("地区", {"en": "Prefecture", "ja": "地区", "ko": "지구", "ru": "округ", "ar": "ولاية", "fr": "préfecture", "es": "prefectura", "de": "Regierungsbezirk"}),
    ("林区", {"en": "Forestry District", "ja": "林区", "ko": "림구", "ru": "лесной район", "ar": "منطقة غابات", "fr": "district forestier", "es": "distrito forestal", "de": "Forstbezirk"}),
    ("新区", {"en": "New Area", "ja": "新区", "ko": "신구", "ru": "новый район", "ar": "منطقة جديدة", "fr": "nouveau district", "es": "nueva área", "de": "Neuer Bezirk"}),
    ("矿区", {"en": "Mining District", "ja": "鉱区", "ko": "광구", "ru": "горнопромышленный район", "ar": "منطقة تعدين", "fr": "district minier", "es": "distrito minero", "de": "Bergbaubezirk"}),
    ("省", {"en": "Province", "ja": "省", "ko": "성", "ru": "провинция", "ar": "مقاطعة", "fr": "province", "es": "provincia", "de": "Provinz"}),
    ("市", {"en": "City", "ja": "市", "ko": "시", "ru": "город", "ar": "مدينة", "fr": "ville", "es": "ciudad", "de": "Stadt"}),
    ("区", {"en": "District", "ja": "区", "ko": "구", "ru": "район", "ar": "منطقة", "fr": "district", "es": "distrito", "de": "Bezirk"}),
    ("县", {"en": "County", "ja": "県", "ko": "현", "ru": "уезд", "ar": "مقاطعة", "fr": "xian", "es": "condado", "de": "Kreis"}),
    ("旗", {"en": "Banner", "ja": "旗", "ko": "기", "ru": "хошун", "ar": "راية", "fr": "bannière", "es": "bandera", "de": "Banner"}),
    ("盟", {"en": "League", "ja": "盟", "ko": "맹", "ru": "аймак", "ar": "عصبة", "fr": "ligue", "es": "liga", "de": "Bund"}),
    ("镇", {"en": "Town", "ja": "鎮", "ko": "진", "ru": "посёлок", "ar": "بلدة", "fr": "bourg", "es": "poblado", "de": "Großgemeinde"}),
    ("乡", {"en": "Township", "ja": "郷", "ko": "향", "ru": "волость", "ar": "بلدة", "fr": "canton", "es": "municipio", "de": "Gemeinde"}),
    ("街道", {"en": "Subdistrict", "ja": "街道", "ko": "가도", "ru": "уличный комитет", "ar": "حي فرعي", "fr": "sous-district", "es": "subdistrito", "de": "Straßenviertel"}),
]

# ---------------------------------------------------------------------------
# Latin normalization & tokenization
# ---------------------------------------------------------------------------

def ascii_fold(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


# Foreign-language administrative prefixes (longest first) -> canonical suffix key (or None to strip without suffix)
_FOREIGN_ADMIN_PREFIXES: list[tuple[str, str | None]] = [
    ("njesia administrative e ", None),
    ("njësia administrative e ", None),
    ("njesia administrative ", None),
    ("njësia administrative ", None),
    ("bashkia e ", "municipality"),
    ("bashkia ", "municipality"),
    ("komuna e ", "town"),
    ("komuna ", "town"),
    ("rrethi i ", "district"),
    ("qarku i ", "county"),
    ("kota administrasi ", "city"),
    ("kabupaten administrasi ", "county"),
    ("municipio autonomo de ", "municipality"),
    ("municipio autónomo de ", "municipality"),
    ("municipio de ", "municipality"),
    ("município de ", "municipality"),
    ("municipio ", "municipality"),
    ("município ", "municipality"),
    ("commune urbaine de ", "municipality"),
    ("commune rurale de ", "town"),
    ("commune de ", "municipality"),
    ("commune d'", "municipality"),
    ("arrondissement de ", "district"),
    ("arrondissement d'", "district"),
    ("departement de ", "department"),
    ("département de ", "department"),
    ("departement du ", "department"),
    ("département du ", "department"),
    ("provincia de ", "province"),
    ("província de ", "province"),
    ("provincia di ", "province"),
    ("departamento de ", "department"),
    ("distrito de ", "district"),
    ("parroquia de ", "parish"),
    ("freguesia de ", "parish"),
    ("comune di ", "municipality"),
    ("comuna ", "town"),
    ("gemeinde ", "municipality"),
    ("kreisfreie stadt ", "city"),
    ("stadtgemeinde ", "city"),
    ("marktgemeinde ", "town"),
    ("landkreis ", "county"),
    ("bezirk ", "district"),
    ("gmina miejsko-wiejska ", "municipality"),
    ("gmina wiejska ", "town"),
    ("gmina miejska ", "city"),
    ("gmina ", "municipality"),
    ("powiat ", "county"),
    ("opstina ", "municipality"),
    ("opština ", "municipality"),
    ("opcina ", "municipality"),
    ("općina ", "municipality"),
    ("obshtina ", "municipality"),
    ("obcina ", "municipality"),
    ("občina ", "municipality"),
    ("kabupaten ", "county"),
    ("kecamatan ", "district"),
    ("kota ", "city"),
]

_FOREIGN_ADMIN_SUFFIXES: list[tuple[str, str | None]] = [
    (" kommun", "municipality"),
    (" kommune", "municipality"),
    (" kunta", "municipality"),
    (" kaupunki", "city"),
    (" jarasi", "district"),
    (" járás", "district"),
    (" okres", "district"),
]


def has_untranslated_foreign_admin_prefix(text: str) -> bool:
    """Return True if `text` starts with a non-English administrative title prefix."""
    raw = " ".join(str(text or "").strip().split())
    if not raw:
        return False
    low = raw.lower()
    folded = ascii_fold(low)
    for pref, _ in _FOREIGN_ADMIN_PREFIXES:
        if (low.startswith(pref) or folded.startswith(ascii_fold(pref))) and len(raw) > len(pref):
            return True
    return False


def normalize_core_place_name(text: str) -> str:
    """Strip parenthetical disambiguators and English/foreign administrative affixes, returning folded lowercase stem."""
    raw = re.sub(r"\s*[（(][^（）()]*[）)]$", "", str(text or "")).strip()
    if "," in raw:
        raw = raw.split(",", 1)[0].strip()
    stem, _ = split_en_stem_and_suffix(raw)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", ascii_fold(stem).lower()).split())


def split_en_stem_and_suffix(text: str) -> tuple[str, str | None]:
    raw = " ".join(str(text or "").strip().split())
    low = raw.lower()
    folded = ascii_fold(low)
    for prefix, suf_key in (
        ("municipal district of ", "municipal district"),
        ("regional district of ", "regional district"),
        ("district council of ", "district"),
        ("municipality of ", "municipality"),
        ("province of ", "province"),
        ("district of ", "district"),
        ("township of ", "township"),
        ("borough of ", "borough"),
        ("county of ", "county"),
        ("parish of ", "parish"),
        ("shire of ", "shire"),
        ("state of ", "state"),
        ("city of ", "city"),
        ("town of ", "town"),
        ("urban okrug ", "urban okrug"),
    ):
        if low.startswith(prefix) and len(raw) > len(prefix):
            return raw[len(prefix) :].strip(), suf_key
    for pref, suf_key in _FOREIGN_ADMIN_PREFIXES:
        pref_folded = ascii_fold(pref)
        if low.startswith(pref) and len(raw) > len(pref):
            return raw[len(pref) :].strip(), suf_key
        if folded.startswith(pref_folded) and len(folded) > len(pref_folded):
            # Slice by word/character alignment on raw when NFC/NFD lengths match
            if len(raw) == len(folded):
                return raw[len(pref_folded) :].strip(), suf_key
    for suf_key, _ in _SUFFIX_TRANSLATIONS:
        if low.endswith(" " + suf_key) and len(raw) > len(suf_key) + 1:
            return raw[: -(len(suf_key) + 1)].strip(), suf_key
    for f_suf, suf_key in _FOREIGN_ADMIN_SUFFIXES:
        if (low.endswith(f_suf) or folded.endswith(ascii_fold(f_suf))) and len(raw) > len(f_suf):
            return raw[: -len(f_suf)].strip(), suf_key
    return raw, None


# ---------------------------------------------------------------------------
# 1. Deterministic Latin -> Japanese Katakana
# ---------------------------------------------------------------------------

_JA_DIGRAPHS = {
    "sha": "シャ", "shi": "シ", "shu": "シュ", "she": "シェ", "sho": "ショ",
    "cha": "チャ", "chi": "チ", "chu": "チュ", "che": "チェ", "cho": "チョ",
    "ja": "ジャ", "ji": "ジ", "ju": "ジュ", "je": "ジェ", "jo": "ジョ",
    "tha": "サ", "thi": "シ", "thu": "ス", "the": "セ", "tho": "ソ",
    "pha": "ファ", "phi": "フィ", "phu": "フ", "phe": "フェ", "pho": "フォ",
    "tsa": "ツァ", "tsi": "ツィ", "tsu": "ツ", "tse": "ツェ", "tso": "ツォ",
    "qua": "クァ", "qui": "クィ", "qu": "ク", "que": "ケ", "quo": "クォ",
    "tion": "ション", "sion": "ジョン", "ough": "オー",
}

_JA_CV = {
    "k": ("カ", "キ", "ク", "ケ", "コ"),
    "g": ("ガ", "ギ", "グ", "ゲ", "ゴ"),
    "s": ("サ", "シ", "ス", "セ", "ソ"),
    "z": ("ザ", "ジ", "ズ", "ゼ", "ゾ"),
    "t": ("タ", "ティ", "トゥ", "テ", "ト"),
    "d": ("ダ", "ディ", "ドゥ", "デ", "ド"),
    "n": ("ナ", "ニ", "ヌ", "ネ", "ノ"),
    "h": ("ハ", "ヒ", "フ", "ヘ", "ホ"),
    "f": ("ファ", "フィ", "フ", "フェ", "フォ"),
    "b": ("バ", "ビ", "ブ", "ベ", "ボ"),
    "p": ("パ", "ピ", "プ", "ペ", "ポ"),
    "m": ("マ", "ミ", "ム", "メ", "モ"),
    "y": ("ヤ", "イ", "ユ", "イェ", "ヨ"),
    "r": ("ラ", "リ", "ル", "レ", "ロ"),
    "l": ("ラ", "リ", "ル", "レ", "ロ"),
    "w": ("ワ", "ウィ", "ウ", "ウェ", "ウォ"),
    "v": ("ヴァ", "ヴィ", "ヴ", "ヴェ", "ヴォ"),
    "c": ("カ", "シ", "ク", "セ", "コ"),
    "j": ("ジャ", "ジ", "ジュ", "ジェ", "ジョ"),
    "q": ("カ", "キ", "ク", "ケ", "コ"),
    "x": ("ザ", "ジ", "ズ", "ゼ", "ゾ"),
}
_JA_VOWELS = {"a": "ア", "i": "イ", "u": "ウ", "e": "エ", "o": "オ"}
_JA_V_IDX = {"a": 0, "i": 1, "u": 2, "e": 3, "o": 4}
_JA_CODA = {
    "k": "ク", "g": "グ", "s": "ス", "z": "ズ", "t": "ト", "d": "ド",
    "n": "ン", "h": "", "f": "フ", "b": "ブ", "p": "プ", "m": "ム",
    "r": "ー", "l": "ル", "v": "ヴ", "c": "ク", "x": "クス", "j": "ジ",
}


def latin_word_to_katakana(word: str) -> str:
    w = re.sub(r"[^a-z]", "", ascii_fold(word).lower())
    if not w:
        return ""
    out = []
    i = 0
    n = len(w)
    while i < n:
        matched = False
        for dg_len in (4, 3):
            if i + dg_len <= n and w[i : i + dg_len] in _JA_DIGRAPHS:
                out.append(_JA_DIGRAPHS[w[i : i + dg_len]])
                i += dg_len
                matched = True
                break
        if matched:
            continue
        if w[i] in _JA_VOWELS:
            out.append(_JA_VOWELS[w[i]])
            i += 1
            continue
        ch = w[i]
        if i + 1 < n and w[i + 1] in _JA_V_IDX and ch in _JA_CV:
            out.append(_JA_CV[ch][_JA_V_IDX[w[i + 1]]])
            i += 2
        elif ch == "n" and (i + 1 == n or w[i + 1] not in _JA_V_IDX):
            out.append("ン")
            i += 1
        elif i + 1 < n and w[i + 1] == ch and ch in "ptkcs":
            out.append("ッ")
            i += 1
        else:
            out.append(_JA_CODA.get(ch, ""))
            i += 1
    return "".join(out)


def latin_to_ja(text: str) -> str:
    stem, suf = split_en_stem_and_suffix(text)
    parts = [latin_word_to_katakana(w) for w in re.split(r"[\s\-]+", stem) if w]
    body = "・".join(p for p in parts if p)
    if not body:
        return ""
    if suf:
        for k, m in _SUFFIX_TRANSLATIONS:
            if k == suf and "ja" in m:
                return body + m["ja"]
    return body


# ---------------------------------------------------------------------------
# 2. Deterministic Latin -> Korean Hangul (syllable assembly)
# ---------------------------------------------------------------------------

_KO_CHOSEONG = ["ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]
_KO_JUNGSEONG = ["ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ", "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ"]
_KO_JONGSEONG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"]

_KO_ONSET_MAP = {
    "k": "ㅋ", "g": "ㄱ", "s": "ㅅ", "z": "ㅈ", "t": "ㅌ", "d": "ㄷ",
    "n": "ㄴ", "h": "ㅎ", "f": "ㅍ", "b": "ㅂ", "p": "ㅍ", "m": "ㅁ",
    "r": "ㄹ", "l": "ㄹ", "w": "ㅇ", "v": "ㅂ", "c": "ㅋ", "j": "ㅈ",
    "q": "ㅋ", "y": "ㅇ", "x": "ㅅ",
}
_KO_VOWEL_MAP = {"a": "ㅏ", "e": "ㅔ", "i": "ㅣ", "o": "ㅗ", "u": "ㅜ"}
_KO_CODA_MAP = {"n": "ㄴ", "m": "ㅁ", "l": "ㄹ", "r": "ㄹ", "k": "ㄱ", "p": "ㅂ", "t": "ㅅ", "g": "ㅇ"}


def _hangul_syl(cho: str, jung: str, jong: str = "") -> str:
    ci = _KO_CHOSEONG.index(cho)
    ji = _KO_JUNGSEONG.index(jung)
    ki = _KO_JONGSEONG.index(jong)
    return chr(0xAC00 + ci * 21 * 28 + ji * 28 + ki)


def latin_word_to_hangul(word: str) -> str:
    w = re.sub(r"[^a-z]", "", ascii_fold(word).lower())
    if not w:
        return ""
    out = []
    i = 0
    n = len(w)
    while i < n:
        if i + 1 < n and w[i : i + 2] == "ch":
            cho = "ㅊ"
            i += 2
        elif i + 1 < n and w[i : i + 2] == "sh":
            cho = "ㅅ"
            i += 2
        elif i + 1 < n and w[i : i + 2] == "th":
            cho = "ㅅ"
            i += 2
        elif w[i] in _KO_VOWEL_MAP:
            cho = "ㅇ"
        else:
            cho = _KO_ONSET_MAP.get(w[i], "ㅇ")
            i += 1
        if i < n and w[i] in _KO_VOWEL_MAP:
            jung = _KO_VOWEL_MAP[w[i]]
            i += 1
        else:
            jung = "ㅡ"
        jong = ""
        if i < n and w[i] in _KO_CODA_MAP and (i + 1 == n or w[i + 1] not in _KO_VOWEL_MAP):
            if i + 1 < n and w[i : i + 2] == "ng" and (i + 2 == n or w[i + 2] not in _KO_VOWEL_MAP):
                jong = "ㅇ"
                i += 2
            else:
                jong = _KO_CODA_MAP[w[i]]
                i += 1
        out.append(_hangul_syl(cho, jung, jong))
    return "".join(out)


def latin_to_ko(text: str) -> str:
    stem, suf = split_en_stem_and_suffix(text)
    parts = [latin_word_to_hangul(w) for w in re.split(r"[\s\-]+", stem) if w]
    body = " ".join(p for p in parts if p)
    if not body:
        return ""
    if suf:
        for k, m in _SUFFIX_TRANSLATIONS:
            if k == suf and "ko" in m:
                return f"{body} {m['ko']}"
    return body


# ---------------------------------------------------------------------------
# 3. Deterministic Latin -> Russian Cyrillic & Arabic
# ---------------------------------------------------------------------------

_RU_DIGRAPHS = {
    "sh": "ш", "ch": "ч", "zh": "ж", "kh": "х", "ts": "ц", "ph": "ф",
    "th": "т", "qu": "кв", "ya": "я", "yu": "ю", "yo": "ё", "ye": "е",
}
_RU_CHARS = {
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г",
    "h": "х", "i": "и", "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н",
    "o": "о", "p": "п", "q": "к", "r": "р", "s": "с", "t": "т", "u": "у",
    "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
}


def latin_word_to_ru(word: str) -> str:
    w = re.sub(r"[^a-z]", "", ascii_fold(word).lower())
    if not w:
        return ""
    out = []
    i = 0
    n = len(w)
    while i < n:
        if i + 2 <= n and w[i : i + 2] in _RU_DIGRAPHS:
            out.append(_RU_DIGRAPHS[w[i : i + 2]])
            i += 2
        else:
            out.append(_RU_CHARS.get(w[i], ""))
            i += 1
    res = "".join(out)
    return res[:1].upper() + res[1:] if res else ""


def latin_to_ru(text: str) -> str:
    stem, suf = split_en_stem_and_suffix(text)
    parts = [latin_word_to_ru(w) for w in re.split(r"[\s\-]+", stem) if w]
    body = " ".join(p for p in parts if p)
    if not body:
        return ""
    if suf:
        for k, m in _SUFFIX_TRANSLATIONS:
            if k == suf and "ru" in m:
                return f"{m['ru']} {body}"
    return body


_AR_DIGRAPHS = {
    "sh": "ش", "ch": "تش", "th": "ث", "kh": "خ", "gh": "غ", "ph": "ف", "qu": "ك",
}
_AR_CHARS = {
    "a": "ا", "b": "ب", "c": "ك", "d": "د", "e": "ي", "f": "ف", "g": "غ",
    "h": "ه", "i": "ي", "j": "ج", "k": "ك", "l": "ل", "m": "م", "n": "ن",
    "o": "و", "p": "ب", "q": "ق", "r": "ر", "s": "س", "t": "ت", "u": "و",
    "v": "ف", "w": "و", "x": "كس", "y": "ي", "z": "ز",
}


def latin_word_to_ar(word: str) -> str:
    w = re.sub(r"[^a-z]", "", ascii_fold(word).lower())
    if not w:
        return ""
    out = []
    i = 0
    n = len(w)
    while i < n:
        if i + 2 <= n and w[i : i + 2] in _AR_DIGRAPHS:
            out.append(_AR_DIGRAPHS[w[i : i + 2]])
            i += 2
        else:
            c = w[i]
            # Omit short medial vowels except initial/long-like positions for cleaner Arabic orthography
            if c in "ae" and 0 < i < n - 1:
                i += 1
                continue
            out.append(_AR_CHARS.get(c, ""))
            i += 1
    return "".join(out)


def latin_to_ar(text: str) -> str:
    stem, suf = split_en_stem_and_suffix(text)
    parts = [latin_word_to_ar(w) for w in re.split(r"[\s\-]+", stem) if w]
    body = " ".join(p for p in parts if p)
    if not body:
        return ""
    if suf:
        for k, m in _SUFFIX_TRANSLATIONS:
            if k == suf and "ar" in m:
                return f"{m['ar']} {body}"
    return body


# ---------------------------------------------------------------------------
# 4. Deterministic Latin -> Chinese Standard Phonetic Syllables (Xinhua-style)
# ---------------------------------------------------------------------------

_ZH_SYL_TABLE = {
    "a": "阿", "ba": "巴", "be": "贝", "bi": "比", "bo": "博", "bu": "布",
    "ca": "卡", "ce": "塞", "ci": "西", "co": "科", "cu": "库",
    "cha": "查", "che": "切", "chi": "奇", "cho": "乔", "chu": "丘",
    "da": "达", "de": "德", "di": "迪", "do": "多", "du": "杜",
    "e": "埃", "fa": "法", "fe": "费", "fi": "菲", "fo": "福", "fu": "富",
    "ga": "加", "ge": "格", "gi": "吉", "go": "戈", "gu": "古",
    "ha": "哈", "he": "赫", "hi": "希", "ho": "霍", "hu": "胡",
    "i": "伊", "ja": "哈", "je": "耶", "ji": "希", "jo": "霍", "ju": "胡",
    "ka": "卡", "ke": "克", "ki": "基", "ko": "科", "ku": "库",
    "la": "拉", "le": "莱", "li": "利", "lo": "洛", "lu": "卢",
    "ma": "马", "me": "梅", "mi": "米", "mo": "莫", "mu": "穆",
    "na": "纳", "ne": "内", "ni": "尼", "no": "诺", "nu": "努",
    "o": "奥", "pa": "帕", "pe": "佩", "pi": "皮", "po": "波", "pu": "普",
    "qua": "夸", "que": "克", "qui": "基", "quo": "科",
    "ra": "拉", "re": "雷", "ri": "里", "ro": "罗", "ru": "鲁",
    "sa": "萨", "se": "塞", "si": "西", "so": "索", "su": "苏",
    "sha": "沙", "she": "谢", "shi": "希", "sho": "肖", "shu": "舒",
    "ta": "塔", "te": "特", "ti": "蒂", "to": "托", "tu": "图",
    "tha": "萨", "the": "瑟", "thi": "西", "tho": "索", "thu": "图",
    "u": "乌", "va": "瓦", "ve": "韦", "vi": "维", "vo": "沃", "vu": "武",
    "wa": "瓦", "we": "韦", "wi": "威", "wo": "沃", "wu": "伍",
    "xa": "萨", "xe": "塞", "xi": "西", "xo": "索", "xu": "苏",
    "ya": "亚", "ye": "耶", "yi": "伊", "yo": "约", "yu": "尤",
    "za": "扎", "ze": "泽", "zi": "齐", "zo": "佐", "zu": "祖",
}
_ZH_CODA_HANZI = {
    "n": "恩", "ng": "昂", "m": "姆", "l": "尔", "r": "尔", "s": "斯",
    "z": "兹", "t": "特", "d": "德", "k": "克", "g": "格", "p": "普",
    "b": "布", "f": "夫", "v": "夫", "x": "克斯",
}
_ZH_ONSET_FALLBACK = {
    "b": "布", "c": "克", "d": "德", "f": "弗", "g": "格", "h": "赫",
    "j": "杰", "k": "克", "l": "尔", "m": "姆", "n": "恩", "p": "普",
    "q": "克", "r": "尔", "s": "斯", "t": "特", "v": "夫", "w": "乌",
    "x": "克斯", "y": "伊", "z": "兹",
}


def latin_word_to_zh(word: str) -> str:
    w = re.sub(r"[^a-z]", "", ascii_fold(word).lower())
    if not w:
        return ""
    out = []
    i = 0
    n = len(w)
    vowels = set("aeiou")
    while i < n:
        matched = False
        for syl_len in (3, 2):
            if i + syl_len <= n and w[i : i + syl_len] in _ZH_SYL_TABLE:
                out.append(_ZH_SYL_TABLE[w[i : i + syl_len]])
                i += syl_len
                # Absorb nasal/liquid coda into clean Hanzi when followed by consonant or end
                if i < n and w[i] in ("n", "m", "r", "l") and (i + 1 == n or w[i + 1] not in vowels):
                    if w[i] == "n" and out[-1] in ("阿", "巴", "卡", "达", "法", "加", "哈", "拉", "马", "纳", "帕", "萨", "塔", "瓦", "亚", "扎"):
                        pass
                    else:
                        out.append(_ZH_CODA_HANZI[w[i]])
                    i += 1
                matched = True
                break
        if matched:
            continue
        ch = w[i]
        if ch in vowels:
            out.append(_ZH_SYL_TABLE[ch])
            i += 1
        elif ch in _ZH_CODA_HANZI and (i + 1 == n or w[i + 1] not in vowels):
            out.append(_ZH_CODA_HANZI[ch])
            i += 1
        else:
            out.append(_ZH_ONSET_FALLBACK.get(ch, ""))
            i += 1
    return "".join(out)


def latin_to_zh(text: str) -> str:
    stem, suf = split_en_stem_and_suffix(text)
    parts = [latin_word_to_zh(w) for w in re.split(r"[\s\-]+", stem) if w]
    body = "·".join(p for p in parts if p)
    if not body:
        return ""
    if suf:
        for k, m in _SUFFIX_TRANSLATIONS:
            if k == suf and "zh" in m:
                return body + m["zh"]
    return body


# ---------------------------------------------------------------------------
# 5. Chinese Hanzi (via pypinyin) -> ja / ko / ru / ar / fr / es / de
# ---------------------------------------------------------------------------

def zh_to_target(zh_text: str, target_lang: str) -> tuple[str, str] | None:
    text = str(zh_text or "").strip()
    if not text or text.isascii():
        return None
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return None

    stem, suf_map = text, {}
    for zh_suf, tmap in _ZH_SUFFIX_TO_TARGET:
        if text.endswith(zh_suf) and len(text) > len(zh_suf):
            stem = text[: -len(zh_suf)].strip()
            suf_map = tmap
            break

    py_parts = [p for p in lazy_pinyin(stem) if p and p.isalpha()]
    if not py_parts:
        return None
    py_word = "".join(py_parts)
    suf = suf_map.get(target_lang, "")

    if target_lang == "ko":
        body = latin_word_to_hangul(py_word)
        return (f"{body}{suf}" if suf else body), "zh_pinyin_to_ko_v1"
    if target_lang == "ja":
        body = latin_word_to_katakana(py_word)
        return (f"{body}{suf}" if suf else body), "zh_pinyin_to_ja_v1"
    if target_lang == "ru":
        body = latin_word_to_ru(py_word)
        return (f"{suf} {body}".strip() if suf else body), "zh_pinyin_to_ru_v1"
    if target_lang == "ar":
        body = latin_word_to_ar(py_word)
        return (f"{suf} {body}".strip() if suf else body), "zh_pinyin_to_ar_v1"
    if target_lang == "en":
        body = "Shaanxi" if stem == "陕西" else py_word.capitalize()
        return (f"{body} {suf}".strip() if suf else body), "zh_pinyin_to_en_v1"
    if target_lang in ("fr", "es", "de"):
        body = "Shaanxi" if stem == "陕西" else py_word.capitalize()
        return (f"{suf} {body}".strip() if suf else body), f"zh_pinyin_to_{target_lang}_v1"
    return None


_RE_DIVISION_NO = re.compile(r"^(?:census\s+)?division\s+no\.?\s*(\d+)$", re.I)
_RE_TRAILING_NO = re.compile(r"^(.+?)\s+no\.?\s*(\d+)$", re.I)


def _extract_trailing_number(stem: str) -> tuple[str, str | None]:
    m = _RE_TRAILING_NO.match(stem.strip())
    if m:
        return m.group(1).strip(), m.group(2)
    return stem, None


def transliterate_entity(
    en_name: str, zh_name: str | None, target_lang: str
) -> tuple[str, str, str] | None:
    """Returns (value, rule_id, input_text) or None."""
    if zh_name and not zh_name.isascii() and any("\u4e00" <= c <= "\u9fff" for c in zh_name):
        if target_lang == "zh-hk" and _OPENCC_S2HK is not None:
            hk_val = _OPENCC_S2HK.convert(zh_name)
            if hk_val:
                return hk_val, "opencc_s2hk", zh_name
        res = zh_to_target(zh_name, target_lang)
        if res and res[0]:
            return res[0], res[1], zh_name

    src = str(en_name or "").strip()
    if not src or src == "Unknown":
        return None

    m_div = _RE_DIVISION_NO.match(src)
    if m_div:
        num = m_div.group(1)
        div_map = {
            "zh": f"第{num}分区",
            "zh-hk": f"第{num}分區",
            "ja": f"第{num}地区",
            "ko": f"제{num}구",
            "ru": f"Округ № {num}",
            "ar": f"القسم رقم {num}",
        }
        if target_lang in div_map:
            return div_map[target_lang], f"numbered_division_{target_lang}_v1", src

    stem_check, suf_check = split_en_stem_and_suffix(src)
    base_stem, num_tag = _extract_trailing_number(stem_check)
    clean_src = f"{base_stem} {suf_check}".strip() if (num_tag and suf_check) else (base_stem if num_tag else src)

    if target_lang == "ja":
        val = latin_to_ja(clean_src)
        if val and num_tag:
            val = f"{val}第{num_tag}"
        return (val, "latin_to_katakana_v1", src) if val else None
    if target_lang == "ko":
        val = latin_to_ko(clean_src)
        if val and num_tag:
            val = f"{val} {num_tag}호"
        return (val, "latin_to_hangul_v1", src) if val else None
    if target_lang == "ru":
        val = latin_to_ru(clean_src)
        if val and num_tag:
            val = f"{val} № {num_tag}"
        return (val, "latin_to_cyrillic_v1", src) if val else None
    if target_lang == "ar":
        val = latin_to_ar(clean_src)
        if val and num_tag:
            val = f"{val} رقم {num_tag}"
        return (val, "latin_to_arabic_v1", src) if val else None
    if target_lang in ("zh", "zh-hk"):
        val = latin_to_zh(clean_src)
        if val and num_tag:
            val = f"{val}第{num_tag}号"
        if val and target_lang == "zh-hk" and _OPENCC_S2HK is not None:
            val = _OPENCC_S2HK.convert(val)
        return (val, f"latin_to_{target_lang}_phonetic_v1", src) if val else None
    return None


def save_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=ROOT / "data/i18n_work/terrabound_i18n.db", help="SQLite warehouse path")
    parser.add_argument("--input", type=Path, help="Optional Schema 1 GeoJSON (when not using --db)")
    parser.add_argument("--concordances", type=Path, default=DEFAULT_CONCORDANCES)
    parser.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    parser.add_argument("--evidence", type=Path, default=DEFAULT_EVIDENCE)
    parser.add_argument("--osm", type=Path, default=DEFAULT_OSM)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--langs", help="Comma-separated target languages (default: zh,zh-hk,ja,ko,ru,ar)")
    osm_grp = parser.add_mutually_exclusive_group()
    osm_grp.add_argument("--enable-osm", dest="enable_osm", action="store_const", const=True, help="Consider ODbL-1.0 `osm` translations as authoritative")
    osm_grp.add_argument("--disable-osm", dest="enable_osm", action="store_const", const=False, help="Ignore ODbL-1.0 `osm` translations so gaps receive deterministic transliteration")
    dr_grp = parser.add_mutually_exclusive_group()
    dr_grp.add_argument("--enable-dr5hn", dest="enable_dr5hn", action="store_const", const=True, help="Consider ODbL-1.0 `dr5hn` translations as authoritative")
    dr_grp.add_argument("--disable-dr5hn", dest="enable_dr5hn", action="store_const", const=False, help="Ignore ODbL-1.0 `dr5hn` translations so gaps receive deterministic transliteration")
    args = parser.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from i18n_builder import load_i18n_config, resolve_entity_name

    languages, overrides, lang_rules = load_i18n_config(
        args.config, enable_osm=args.enable_osm, enable_dr5hn=args.enable_dr5hn
    )
    first_switches = next(iter(lang_rules.values()), {}).get("source_switches", {"osm": False, "dr5hn": False})
    target_langs = (
        [l.strip() for l in args.langs.split(",") if l.strip()]
        if args.langs
        else [l for l in languages if l in ("en", "zh", "zh-hk", "ja", "ko", "ru", "ar", "fr", "es", "de")]
    )

    # Direct SQLite warehouse mode (primary)
    if args.db.is_file() and not args.input:
        from db_manager import (
            open_db,
            resolve_all,
            resolve_source_switches,
            sync_config_to_db,
            upsert_translation,
            utc_now,
        )

        conn = open_db(args.db)
        try:
            db_cfg, db_lang_rules = sync_config_to_db(conn, args.config)
            switches = resolve_source_switches(
                db_cfg, enable_osm=args.enable_osm, enable_dr5hn=args.enable_dr5hn
            )
            placeholders = ",".join("?" for _ in target_langs)
            # Clear stale rule-generated transliterations for target_langs so newly added
            # authoritative names win and updated prefix-stripping rules apply cleanly.
            conn.execute(
                f"DELETE FROM translations WHERE source_code = 'transliteration' AND lang_code IN ({placeholders})",
                target_langs,
            )
            resolve_all(conn, switches=switches)
            now = utc_now()
            counts = {l: 0 for l in target_langs}
            en_map = {
                r["stable_id"]: r["final_name"]
                for r in conn.execute("SELECT stable_id, final_name FROM resolved_names WHERE lang_code = 'en'")
            }
            zh_map = {
                r["stable_id"]: r["final_name"]
                for r in conn.execute("SELECT stable_id, final_name FROM resolved_names WHERE lang_code = 'zh' AND chosen_source NOT IN ('english_fallback','local_fallback','transliteration')")
            }
            # Transliterate `en` first when included so `fr`/`es`/`de` can also benefit from clean English names
            ordered_langs = (["en"] + [l for l in target_langs if l != "en"]) if "en" in target_langs else list(target_langs)
            for pass_langs in (["en"], [l for l in ordered_langs if l != "en"]):
                if not pass_langs:
                    continue
                ph_sub = ",".join("?" for _ in pass_langs)
                rows = conn.execute(
                    f"""
                    SELECT r.stable_id, r.lang_code, e.country_code
                    FROM resolved_names r
                    JOIN entities e ON e.stable_id = r.stable_id
                    WHERE r.lang_code IN ({ph_sub})
                      AND r.chosen_source IN ('english_fallback', 'local_fallback')
                    """,
                    pass_langs,
                ).fetchall()
                for r in rows:
                    sid, lang, c_code = r["stable_id"], r["lang_code"], r["country_code"]
                    zh_hint = zh_map.get(sid) if (lang == "zh-hk" or c_code == "CN") else None
                    res = transliterate_entity(en_map.get(sid, ""), zh_hint, lang)
                    if res:
                        val, rule_id, inp = res
                        upsert_translation(
                            conn, sid, lang, "transliteration", val, db_lang_rules, now,
                            rule_id=rule_id, input_text=inp,
                        )
                        counts[lang] += 1
                        if lang == "en":
                            en_map[sid] = val
                conn.commit()
                resolve_all(conn, switches=switches)
            print(f"Direct SQLite transliteration complete ({args.db}): {counts}", flush=True)
        finally:
            conn.close()
        return

    external_db = json.loads(args.concordances.read_text(encoding="utf-8")) if args.concordances.is_file() else {}
    if args.evidence.is_file():
        for sid, langs in json.loads(args.evidence.read_text(encoding="utf-8")).items():
            if isinstance(langs, dict):
                external_db.setdefault(sid, {}).update(langs)
    osm_db = (
        json.loads(args.osm.read_text(encoding="utf-8"))
        if (first_switches.get("osm", False) and args.osm.is_file())
        else {}
    )
    enrichment_db = json.loads(args.enrichment.read_text(encoding="utf-8")) if args.enrichment.is_file() else {}

    trans_db: dict[str, dict[str, dict]] = {}
    counts: dict[str, int] = {l: 0 for l in target_langs}
    seen_sids: set[str] = set()

    print(f"Generating deterministic transliterations from {args.input}...", flush=True)
    for feat in geojson_features(args.input):
        props = feat.get("properties") or {}
        for level in ("adm0", "adm1", "adm2", "adm3", "adm4"):
            unit = props.get(level)
            if not unit:
                continue
            sid = unit["stable_id"]
            if sid in seen_sids:
                continue
            seen_sids.add(sid)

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
            if sid in overrides:
                names.update(overrides[sid])
            en_fallback = str(names.get("en") or (unit.get("name") or {}).get("en") or "").strip()
            local_name = str(names.get("local") or (unit.get("name") or {}).get("local") or "").strip()
            zh_hint = str((unit.get("name") or {}).get("zh") or names.get("zh") or "").strip()

            # Resolve best English name (including Wikidata/GeoNames en) as transliteration input
            en_best, _, _ = resolve_entity_name(
                names, conc, "en", en_fallback, local_name, external_db, identity=sid, osm_dict=osm_db
            )

            for lang in target_langs:
                rules = lang_rules.get(lang, {})
                _, _, src = resolve_entity_name(
                    names,
                    conc,
                    lang,
                    en_fallback,
                    local_name,
                    external_db,
                    identity=sid,
                    source_priority=rules.get("source_priority"),
                    require_non_ascii=bool(rules.get("require_non_ascii", False)),
                    script_re=rules.get("script_regex"),
                    osm_dict=osm_db,
                )
                if src not in ("english_fallback", "local_fallback"):
                    continue
                res = transliterate_entity(en_best, zh_hint if sid.startswith("CN_") else None, lang)
                if res:
                    val, rule_id, inp = res
                    trans_db.setdefault(sid, {})[lang] = {
                        "value": val,
                        "source": "transliteration",
                        "rule": rule_id,
                        "input": inp,
                    }
                    counts[lang] += 1

    save_json_atomic(args.output, trans_db)
    print(f"Saved {len(trans_db):,} transliterated entities to {args.output}: {counts}", flush=True)


if __name__ == "__main__":
    main()
