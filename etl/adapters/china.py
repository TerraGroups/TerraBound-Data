"""China GB/T 2260 & Tianditu overlay adapter."""
from __future__ import annotations

from typing import Optional

from . import OverlayAdapter

_MUNICIPALITIES = {"110000", "120000", "310000", "500000"}

_CHINA_PROVINCES = {
    "110000": ("北京市", "Beijing"),
    "120000": ("天津市", "Tianjin"),
    "130000": ("河北省", "Hebei Province"),
    "140000": ("山西省", "Shanxi Province"),
    "150000": ("内蒙古自治区", "Inner Mongolia Autonomous Region"),
    "210000": ("辽宁省", "Liaoning Province"),
    "220000": ("吉林省", "Jilin Province"),
    "230000": ("黑龙江省", "Heilongjiang Province"),
    "310000": ("上海市", "Shanghai"),
    "320000": ("江苏省", "Jiangsu Province"),
    "330000": ("浙江省", "Zhejiang Province"),
    "340000": ("安徽省", "Anhui Province"),
    "350000": ("福建省", "Fujian Province"),
    "360000": ("江西省", "Jiangxi Province"),
    "370000": ("山东省", "Shandong Province"),
    "410000": ("河南省", "Henan Province"),
    "420000": ("湖北省", "Hubei Province"),
    "430000": ("湖南省", "Hunan Province"),
    "440000": ("广东省", "Guangdong Province"),
    "450000": ("广西壮族自治区", "Guangxi Zhuang Autonomous Region"),
    "460000": ("海南省", "Hainan Province"),
    "500000": ("重庆市", "Chongqing"),
    "510000": ("四川省", "Sichuan Province"),
    "520000": ("贵州省", "Guizhou Province"),
    "530000": ("云南省", "Yunnan Province"),
    "540000": ("西藏自治区", "Tibet Autonomous Region"),
    "610000": ("陕西省", "Shaanxi Province"),
    "620000": ("甘肃省", "Gansu Province"),
    "630000": ("青海省", "Qinghai Province"),
    "640000": ("宁夏回族自治区", "Ningxia Hui Autonomous Region"),
    "650000": ("新疆维吾尔自治区", "Xinjiang Uygur Autonomous Region"),
    "710000": ("台湾省", "Taiwan Province"),
    "810000": ("香港特别行政区", "Hong Kong SAR"),
    "820000": ("澳门特别行政区", "Macao SAR"),
}


_SUFFIX_EN = (
    ("特别行政区", "Special Administrative Region"),
    ("壮族自治区", "Zhuang Autonomous Region"),
    ("回族自治区", "Hui Autonomous Region"),
    ("维吾尔自治区", "Uygur Autonomous Region"),
    ("自治区", "Autonomous Region"),
    ("自治州", "Autonomous Prefecture"),
    ("自治县", "Autonomous County"),
    ("民族乡", "Ethnic Township"),
    ("街道办事处", "Subdistrict"),
    ("街道", "Subdistrict"),
    ("林区", "Forestry District"),
    ("特区", "Special District"),
    ("苏木", "Sum"),
    ("省", "Province"),
    ("市", "City"),
    ("区", "District"),
    ("县", "County"),
    ("旗", "Banner"),
    ("镇", "Town"),
    ("乡", "Township"),
    ("地区", "Prefecture"),
    ("盟", "League"),
)


class ChinaGb2260Adapter(OverlayAdapter):
    name = "china_gb2260"
    country_codes = ("CN",)

    def default_township_scheme(self, base_scheme: str) -> str:
        return "gb10114" if base_scheme == "gb2260" else base_scheme

    def should_skip_feature(self, props: dict, geometry: dict) -> bool:
        if super().should_skip_feature(props, geometry):
            return True
        return str(props.get("name", "")).strip() == "境界线"

    def normalize_code(self, raw_code: str, level: str) -> str:
        code = str(raw_code).strip()
        if level == "township":
            if code.startswith("156") and len(code) == 12:
                return code[3:]
            if len(code) == 12 and code.isdigit() and code.endswith("000"):
                return code[:9]
            return code
        if code.startswith("156") and len(code) == 9:
            return code[3:]
        return code

    def infer_parents(
        self, code: str, props: dict, level: str, strategy_cfg: dict
    ) -> tuple[Optional[str], Optional[str]]:
        if level == "city":
            prov = code[:2] + "0000"
            return prov, None
        if level == "district":
            prov = code[:2] + "0000"
            # Municipalities (11/12/31/50) and provincial-direct units (xx90xx) have no intermediate prefecture city
            city = None if (prov in _MUNICIPALITIES or code[2:4] == "90") else code[:4] + "00"
            return prov, city
        return None, None

    def builtin_provinces(self) -> dict[str, dict]:
        return {
            code: {"code": code, "name": {"zh": zh, "en": en, "local": zh}, "level": 1}
            for code, (zh, en) in _CHINA_PROVINCES.items()
        }

    def infer_township_parents(
        self, code: str, props: dict, strategy_cfg: dict
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        if len(code) < 6:
            return None, None, None
        prov = code[:2] + "0000"
        city = None if prov in _MUNICIPALITIES else code[:4] + "00"
        dist = code[:6]
        if city and dist == city:
            dist = None
        return prov, city, dist

    def normalize_match_name(self, name: str, level: str) -> str:
        s = super().normalize_match_name(name, level)
        for suffix in (
            "特别行政区", "壮族自治区", "回族自治区", "维吾尔自治区", "自治区",
            "自治州", "林区", "特区", "省", "市", "区", "县", "旗", "地区", "盟",
            " province", " municipality", " city", " district", " county",
        ):
            if s.endswith(suffix) and len(s) > len(suffix):
                s = s[: -len(suffix)].strip()
                break
        return s

    def fallback_english_name(self, local_name: str, level: str) -> str:
        text = str(local_name or "").strip()
        if not text:
            return ""
        if text.isascii():
            return text
        try:
            from pypinyin import lazy_pinyin
        except ImportError:
            return ""
        stem, suffix_en = text, ""
        for suffix_zh, en_label in _SUFFIX_EN:
            if text.endswith(suffix_zh) and len(text) > len(suffix_zh):
                stem = text[: -len(suffix_zh)].strip()
                suffix_en = en_label
                break
        stem_en = "".join(part for part in lazy_pinyin(stem) if part).capitalize()
        if not stem_en:
            return ""
        return f"{stem_en} {suffix_en}".strip()
