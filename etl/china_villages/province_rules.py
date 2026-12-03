#!/usr/bin/env python3
"""Province registry, dataset selection, deduplication, and field extraction rules for all 33 provincial units."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProvinceSpec:
    code: str          # 6-digit GB/T 2260 code (e.g. "110000")
    slug: str          # ASCII filename slug (e.g. "beijing")
    name_zh: str       # Official Chinese name
    name_en: str       # Official English name
    zip_file: str      # Release zip filename
    is_municipality: bool = False
    is_sar: bool = False
    is_special_multi: bool = False


PROVINCES: list[ProvinceSpec] = [
    ProvinceSpec("110000", "beijing", "北京市", "Beijing", "village-boundaries-beijing.zip", is_municipality=True),
    ProvinceSpec("120000", "tianjin", "天津市", "Tianjin", "village-boundaries-tianjin.zip", is_municipality=True),
    ProvinceSpec("130000", "hebei", "河北省", "Hebei Province", "village-boundaries-hebei.zip"),
    ProvinceSpec("140000", "shanxi", "山西省", "Shanxi Province", "village-boundaries-shanxi.zip"),
    ProvinceSpec("150000", "neimenggu", "内蒙古自治区", "Inner Mongolia Autonomous Region", "village-boundaries-neimenggu.zip", is_special_multi=True),
    ProvinceSpec("210000", "liaoning", "辽宁省", "Liaoning Province", "village-boundaries-liaoning.zip"),
    ProvinceSpec("220000", "jilin", "吉林省", "Jilin Province", "village-boundaries-jilin.zip"),
    ProvinceSpec("230000", "heilongjiang", "黑龙江省", "Heilongjiang Province", "village-boundaries-heilongjiang.zip", is_special_multi=True),
    ProvinceSpec("310000", "shanghai", "上海市", "Shanghai", "village-boundaries-shanghai.zip", is_municipality=True, is_special_multi=True),
    ProvinceSpec("320000", "jiangsu", "江苏省", "Jiangsu Province", "village-boundaries-jiangsu.zip"),
    ProvinceSpec("330000", "zhejiang", "浙江省", "Zhejiang Province", "village-boundaries-zhejiang.zip", is_special_multi=True),
    ProvinceSpec("340000", "anhui", "安徽省", "Anhui Province", "village-boundaries-anhui.zip"),
    ProvinceSpec("350000", "fujian", "福建省", "Fujian Province", "village-boundaries-fujian.zip"),
    ProvinceSpec("360000", "jiangxi", "江西省", "Jiangxi Province", "village-boundaries-jiangxi.zip", is_special_multi=True),
    ProvinceSpec("370000", "shandong", "山东省", "Shandong Province", "village-boundaries-shandong.zip", is_special_multi=True),
    ProvinceSpec("410000", "henan", "河南省", "Henan Province", "village-boundaries-henan.zip"),
    ProvinceSpec("420000", "hubei", "湖北省", "Hubei Province", "village-boundaries-hubei.zip"),
    ProvinceSpec("430000", "hunan", "湖南省", "Hunan Province", "village-boundaries-hunan.zip"),
    ProvinceSpec("440000", "guangdong", "广东省", "Guangdong Province", "village-boundaries-guangdong.zip", is_special_multi=True),
    ProvinceSpec("450000", "guangxi", "广西壮族自治区", "Guangxi Zhuang Autonomous Region", "village-boundaries-guangxi.zip"),
    ProvinceSpec("460000", "hainan", "海南省", "Hainan Province", "village-boundaries-hainan.zip"),
    ProvinceSpec("500000", "chongqing", "重庆市", "Chongqing", "village-boundaries-chongqing.zip", is_municipality=True),
    ProvinceSpec("510000", "sichuan", "四川省", "Sichuan Province", "village-boundaries-sichuan.zip"),
    ProvinceSpec("520000", "guizhou", "贵州省", "Guizhou Province", "village-boundaries-guizhou.zip"),
    ProvinceSpec("530000", "yunnan", "云南省", "Yunnan Province", "village-boundaries-yunnan.zip"),
    ProvinceSpec("540000", "xizang", "西藏自治区", "Tibet Autonomous Region", "village-boundaries-xizang.zip"),
    ProvinceSpec("610000", "shaanxi", "陕西省", "Shaanxi Province", "village-boundaries-shaanxi.zip", is_special_multi=True),
    ProvinceSpec("620000", "gansu", "甘肃省", "Gansu Province", "village-boundaries-gansu.zip"),
    ProvinceSpec("630000", "qinghai", "青海省", "Qinghai Province", "village-boundaries-qinghai.zip"),
    ProvinceSpec("640000", "ningxia", "宁夏回族自治区", "Ningxia Hui Autonomous Region", "village-boundaries-ningxia.zip"),
    ProvinceSpec("650000", "xinjiang", "新疆维吾尔自治区", "Xinjiang Uygur Autonomous Region", "village-boundaries-xinjiang.zip"),
    ProvinceSpec("810000", "hongkong", "香港特别行政区", "Hong Kong SAR", "village-boundaries-hongkong.zip", is_sar=True, is_special_multi=True),
    ProvinceSpec("820000", "macau", "澳门特别行政区", "Macao SAR", "village-boundaries-macau.zip", is_sar=True, is_special_multi=True),
]

PROVINCES_BY_SLUG: dict[str, ProvinceSpec] = {p.slug: p for p in PROVINCES}


# Priority-ordered raw DBF field candidates mapped to canonical roles
FIELD_CANDIDATES: dict[str, tuple[str, ...]] = {
    "province_code": ("省代码", "省级码", "省级区划", "sheng", "SHENG"),
    "province_name": ("省级", "省级名", "省级名称", "sheng_name", "SHENG_MC"),
    "city_code": (
        "市代码", "市代码_", "市代码_1", "市级区划", "地市码", "CITY_CODE", "citycode",
        "shi", "SHI", "DSDM", "SJXZQDM", "DQDM", "adcode",
    ),
    "city_name": (
        "市级", "市名", "市名_1", "市级名称", "地市名", "地市级", "市名称", "市区名",
        "CITY_NAME", "cityname", "shi_name", "SHI_MC", "DSName", "SJXZQMC",
        "DSJGZQYMC", "DQMC", "adname",
    ),
    "county_code": (
        "区县码", "县代码", "县代码_", "县区代", "县区代_", "区县级区", "COUNTY_COD",
        "xian", "QXDM", "XJXZQDM", "DistID", "DistID_1", "DISTRICTID", "XJDM", "XJDM1",
    ),
    "county_name": (
        "区县级", "区县名", "区县名称", "县名", "县名称", "县区名", "县区名_", "COUNTY_NAM",
        "xian_name", "XIAN_MC", "XIAN", "QXMC", "XJXZQMC", "QXJGZQYMC",
        "DistName", "DistName_1", "XJMC", "XJMC1", "所属区域",
    ),
    "township_code": (
        "乡镇码", "乡代码", "乡镇代", "乡镇_12", "镇代码_", "街道码", "街道代码",
        "TOWN_CODE", "xiang", "XIANG", "XZXZQDM", "XZJDM",
        "StreetID", "StreetCODE", "STREET_ID", "STREET_COD",
    ),
    "township_name": (
        "乡镇级", "乡镇名", "乡镇名_", "乡名称", "乡镇街道", "街道名称", "所属街道",
        "TOWN_NAME", "xiang_name", "XIANG_MC", "XZXZQMC", "XZJMC",
        "StreetName", "StreetNa_1", "SJGZQYMC", "XZJGZQYMC",
    ),
    "village_code": (
        "村代码", "村级码", "村级代码", "居委会编码", "村代码_",
        "XZQDM", "xzqdm", "AREA_CODE", "PAC", "code", "CODE", "CJDCQDM",
        "zldwdm", "area_code", "sqbm", "SQBM", "CUNDM", "CUN", "comid", "comid_1",
        "BLOCK_CODE", "BLOCK_CO_1", "BLOCK_ID", "CSDI_ADMIN", "AREA_ID", "CACODE",
        "DJZQDM", "CZCUNDM", "SQCDM", "XZBM", "pcode", "BSM", "ZONA",
    ),
    "village_name": (
        "村名称", "村级名", "村名", "村级", "行政村", "居委会名称", "名称",
        "XZQMC", "xzqmc", "NAME", "name", "Name", "CJDCQMC", "zldwmc", "area_name",
        "sqmc", "CUNMC", "CUN_MC", "cun_name", "cun", "comname", "comname_1",
        "BLOCK_NAME", "NAME_TC", "NAME_EN", "CNAME", "ENAME", "PNAME", "SNAME",
        "DJZQMC", "CZCUNMC", "SQCMC", "CJGZQYMC", "XZQM",
    ),
    "note": ("备注", "BZ", "Note_", "HDMC", "desc", "特注", "MS"),
}


def pick_field(attrs: dict, role: str) -> str:
    """Extract first non-empty string value for a semantic role from raw DBF attributes."""
    for col in FIELD_CANDIDATES.get(role, ()):
        if col in attrs:
            val = attrs[col]
            if val is not None:
                s = str(val).strip()
                if s and s.lower() not in ("none", "null", "nan", "<null>"):
                    return s
    return ""


def clean_code_str(raw: object) -> str:
    """Normalize numeric/float-formatted code strings (e.g. '110101001001.0' -> '110101001001')."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s or s.lower() in ("none", "null", "nan", "<null>"):
        return ""
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    return s
