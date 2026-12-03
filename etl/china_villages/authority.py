#!/usr/bin/env python3
"""Authoritative NBS 5-level (2024 + historical 2010-2023) & SAR verification engine."""
from __future__ import annotations

from dataclasses import dataclass
import csv
import gzip
from pathlib import Path
import re
from typing import Optional

try:
    from pypinyin import lazy_pinyin
except ImportError:
    lazy_pinyin = None


SUFFIX_EN = (
    ("特别行政区", "Special Administrative Region"),
    ("壮族自治区", "Zhuang Autonomous Region"),
    ("回族自治区", "Hui Autonomous Region"),
    ("维吾尔自治区", "Uygur Autonomous Region"),
    ("自治区", "Autonomous Region"),
    ("自治州", "Autonomous Prefecture"),
    ("自治县", "Autonomous County"),
    ("民族乡", "Ethnic Township"),
    ("街道办事处", "Subdistrict"),
    ("社区居民委员会", "Community"),
    ("社区居委会", "Community"),
    ("居民委员会", "Community"),
    ("村民委员会", "Village"),
    ("居委会", "Community"),
    ("村委会", "Village"),
    ("街道", "Subdistrict"),
    ("神农架林区", "Shennongjia Forestry District"),
    ("特区", "Special District"),
    ("苏木", "Sum"),
    ("嘎查", "Gacha"),
    ("社区", "Community"),
    ("省", "Province"),
    ("市", "City"),
    ("区", "District"),
    ("县", "County"),
    ("旗", "Banner"),
    ("镇", "Town"),
    ("乡", "Township"),
    ("村", "Village"),
    ("堂区", "Parish"),
    ("地区", "Prefecture"),
    ("盟", "League"),
)

_NORM_STRIP_SUFFIXES = (
    "村民委员会",
    "居民委员会",
    "社区居委会",
    "社区居民委员会",
    "村委工作站",
    "居委工作站",
    "管理委员会",
    "村委会",
    "居委会",
    "社区居委",
    "街道办事处",
    "办事处",
    "管委会",
    "工作站",
    "管理区",
    "居委",
    "村委",
    "社区",
    "行政村",
    "自然村",
    "村",
    "街道",
    "民族乡",
    "镇",
    "乡",
    "苏木",
)

_RE_PUNCT = re.compile(r"[\s\u3000\-_()（）·•.。,/／]+")
_RE_TRAIL_DUP = re.compile(r"[(（\[]\d+[)）\]]\s*$")
_RE_SUSPICIOUS_MOJIBAKE = re.compile(r"[\u0080-\u00b6\u00b8-\u07ff]")
_RE_CJK_OR_PUNCT = re.compile(r"^[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef\u00b7A-Za-z0-9\s\-_()（）·•.。,/／]+$")
_RE_DI_ORDINAL = re.compile(r"第([一二三四五六七八九十]+)")


def repair_utf8_gbk_mojibake(text: str) -> tuple[str, bool]:
    """Recover GBK Chinese text previously saved/decoded as 2-byte UTF-8 glyphs (e.g. '̨Ӫ' -> '台营')."""
    s = str(text or "")
    if not s or not _RE_SUSPICIOUS_MOJIBAKE.search(s):
        return s, False

    def _valid_cjk(cand: str) -> bool:
        return bool(
            cand
            and cand != s
            and _RE_CJK_OR_PUNCT.match(cand)
            and any("\u4e00" <= ch <= "\u9fff" for ch in cand)
        )

    try:
        cand = s.encode("utf-8").decode("gbk")
        if _valid_cjk(cand):
            return cand, True
    except UnicodeError:
        pass

    # Segment-level fallback if string mixes normal CJK and mojibake spans
    changed = False

    def _repl(m: re.Match[str]) -> str:
        nonlocal changed
        seg = m.group(0)
        try:
            dec = seg.encode("utf-8").decode("gbk")
            if dec and any("\u4e00" <= ch <= "\u9fff" for ch in dec):
                changed = True
                return dec
        except UnicodeError:
            pass
        return seg

    out = re.sub(r"[\u0080-\u07ff]+", _repl, s)
    if changed and _valid_cjk(out):
        return out, True
    return s, False


def norm_zh_name(name: str) -> str:
    """Normalize Chinese division name for fuzzy authoritative matching."""
    raw = _RE_TRAIL_DUP.sub("", str(name or "").strip())
    s = _RE_PUNCT.sub("", raw)
    if not s:
        return ""
    for suffix in _NORM_STRIP_SUFFIXES:
        if s.endswith(suffix) and len(s) > len(suffix) + 1:
            s = s[: -len(suffix)]
            break
    return s


def norm_zh_name_loose(name: str) -> str:
    """Looser normalization for unique matching within a single verified township."""
    s = norm_zh_name(name)
    if not s:
        return ""
    for tail in ("社区", "村", "委", "庄"):
        if s.endswith(tail) and len(s) > len(tail) + 1:
            s = s[: -len(tail)]
            break
    return _RE_DI_ORDINAL.sub(r"\1", s)


def fallback_en_name(zh_name: str, fallback_code: str = "") -> str:
    """Convert Chinese administrative name to readable ASCII English via pypinyin."""
    text = str(zh_name or "").strip()
    if not text:
        return fallback_code or "Unknown"
    if text.isascii():
        return text
    if lazy_pinyin is None:
        return fallback_code or "Unknown"
    stem, suffix_en = text, ""
    for suffix_zh, en_label in SUFFIX_EN:
        if text.endswith(suffix_zh) and len(text) > len(suffix_zh):
            stem = text[: -len(suffix_zh)].strip()
            suffix_en = en_label
            break
    parts = [p for p in lazy_pinyin(stem) if p]
    clean_parts = []
    for p in parts:
        ascii_p = "".join(ch for ch in p if ch.isalnum())
        if ascii_p:
            clean_parts.append(ascii_p.capitalize())
    stem_en = "".join(clean_parts)
    if not stem_en:
        return fallback_code or "Unknown"
    return f"{stem_en} {suffix_en}".strip()


@dataclass(frozen=True)
class NbsEntry:
    code12: str
    name: str
    level: int        # 1..5
    parent12: str
    urban_code: str
    year: int

    @property
    def code_short(self) -> str:
        if self.level == 1:
            return self.code12[:2] + "0000"
        if self.level == 2:
            return self.code12[:4] + "00"
        if self.level == 3:
            return self.code12[:6]
        if self.level == 4:
            return self.code12[:9]
        return self.code12


class ProvinceNbsAuthority:
    """In-memory NBS 2024 + historical 2010-2023 lookup scoped to ONE province."""

    def __init__(self, prov_code: str, nbs_dir: Path) -> None:
        self.prov_code = prov_code
        self.prov_prefix2 = prov_code[:2]
        self.by_code2024: dict[str, NbsEntry] = {}
        self.by_short2024: dict[str, NbsEntry] = {}
        self.by_parent_exact: dict[tuple[str, str], list[NbsEntry]] = {}
        self.by_parent_norm: dict[tuple[str, str], list[NbsEntry]] = {}
        self.by_parent_loose: dict[tuple[str, str], list[NbsEntry]] = {}
        self.by_county_norm: dict[tuple[str, str], list[NbsEntry]] = {}
        self.by_prov_norm: dict[tuple[int, str], list[NbsEntry]] = {}
        self.hist_by_code: dict[str, NbsEntry] = {}
        self.hist_by_short: dict[str, NbsEntry] = {}
        self.hist_by_county_norm: dict[tuple[str, str], list[NbsEntry]] = {}
        self.counts_2024: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}

        if not prov_code.startswith(("81", "82", "71")):
            self._load_year(nbs_dir / "area_code_2024.csv.gz", 2024, is_current=True)
            for y in (2023, 2022, 2021, 2020, 2019, 2018, 2017, 2010):
                p = nbs_dir / f"area_code_{y}.csv.gz"
                if p.is_file():
                    self._load_year(p, y, is_current=False)

    def _iter_prov_rows(self, gz_path: Path, year: int):
        if not gz_path.is_file():
            return
        prefix = self.prov_prefix2
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            reader = csv.reader(fh)
            for parts in reader:
                if not parts:
                    continue
                first = parts[0].strip()
                # Format A (2017): level,prov2,prov_name[,city12,city_name[,county12,county_name[,town12,town_name[,vill12,vill_name]]]]
                if len(first) == 1 and first in ("1", "2", "3", "4", "5"):
                    if len(parts) < 3 or parts[1].strip() != prefix:
                        continue
                    level = int(first)
                    if level == 1:
                        code12 = prefix + "0000000000"
                        name = parts[2].strip()
                        parent = "0"
                    else:
                        if len(parts) < 2 * level + 1:
                            continue
                        code12 = parts[2 * level - 1].strip().ljust(12, "0")[:12]
                        name = parts[2 * level].strip()
                        parent = (
                            (prefix + "0000000000")
                            if level == 2
                            else parts[2 * (level - 1) - 1].strip().ljust(12, "0")[:12]
                        )
                    if not code12.isdigit():
                        continue
                    yield NbsEntry(code12=code12, name=name, level=level, parent12=parent, urban_code="0", year=year)
                    continue

                # Format B (2010, 2018-2024): code12,name,level,parent12[,urban_code]
                if not first.startswith(prefix) or not first.isdigit() or len(parts) < 4:
                    continue
                code12 = first.ljust(12, "0")[:12]
                name = parts[1].strip()
                try:
                    level = int(parts[2].strip())
                except ValueError:
                    continue
                p_raw = parts[3].strip()
                parent = p_raw.ljust(12, "0")[:12] if p_raw and p_raw != "0" else "0"
                urban = parts[4].strip() if len(parts) > 4 else "0"
                yield NbsEntry(code12=code12, name=name, level=level, parent12=parent, urban_code=urban, year=year)

    def _load_year(self, gz_path: Path, year: int, is_current: bool) -> None:
        for entry in self._iter_prov_rows(gz_path, year):
            if is_current:
                self.by_code2024[entry.code12] = entry
                self.by_short2024[entry.code_short] = entry
                self.counts_2024[entry.level] = self.counts_2024.get(entry.level, 0) + 1
                self.by_parent_exact.setdefault((entry.parent12, entry.name), []).append(entry)
                nrm = norm_zh_name(entry.name)
                if nrm:
                    self.by_parent_norm.setdefault((entry.parent12, nrm), []).append(entry)
                    self.by_prov_norm.setdefault((entry.level, nrm), []).append(entry)
                    if entry.level in (4, 5):
                        county_key = entry.code12[:6]
                        self.by_county_norm.setdefault((county_key, nrm), []).append(entry)
                loose = norm_zh_name_loose(entry.name)
                if loose:
                    self.by_parent_loose.setdefault((entry.parent12, loose), []).append(entry)
            else:
                # Only retain historical entries not already present in 2024 or a newer historical year
                if entry.code12 not in self.by_code2024 and entry.code12 not in self.hist_by_code:
                    self.hist_by_code[entry.code12] = entry
                    if entry.code_short not in self.by_short2024 and entry.code_short not in self.hist_by_short:
                        self.hist_by_short[entry.code_short] = entry
                    if entry.level in (4, 5):
                        nrm = norm_zh_name(entry.name)
                        if nrm:
                            key = (entry.code12[:6], nrm)
                            lst = self.hist_by_county_norm.setdefault(key, [])
                            if not lst:
                                lst.append(entry)

    def lookup_unit(self, code: str) -> Optional[NbsEntry]:
        c = code.strip()
        if not c or not c.isdigit():
            return None
        if c in self.by_short2024:
            return self.by_short2024[c]
        c12 = c.ljust(12, "0")[:12]
        return self.by_code2024.get(c12)

    def lookup_hist(self, code: str) -> Optional[NbsEntry]:
        c = code.strip()
        if not c or not c.isdigit():
            return None
        if c in self.hist_by_short:
            return self.hist_by_short[c]
        c12 = c.ljust(12, "0")[:12]
        return self.hist_by_code.get(c12)

    def verify_village_or_township(
        self,
        raw_code: str,
        raw_name: str,
        level: int,
        county_code6: str = "",
        township_code9: str = "",
    ) -> tuple[str, str, str, dict]:
        """
        Verify a record (level 4 or 5) against NBS 2024 + historical NBS 2010-2023.
        Returns: (status, final_code, final_name, detail_dict)
        status in:
          - VERIFIED_EXACT
          - VERIFIED_NAME_NORMALIZED
          - RENAMED_IN_AUTHORITY
          - CODE_REMAPPED_BY_NAME
          - ABOLISHED_OR_MERGED
          - INVALID_OR_UNVERIFIED
        """
        code_clean = raw_code.strip()
        if len(code_clean) == 19 and code_clean.isdigit() and code_clean.endswith("0000000"):
            code_clean = code_clean[:12]
        name_clean, _ = repair_utf8_gbk_mojibake(raw_name.strip())
        nrm = norm_zh_name(name_clean)

        # 1. Direct code match in NBS 2024
        entry2024: Optional[NbsEntry] = None
        if code_clean.isdigit():
            if level == 4:
                c9 = code_clean[:9] if len(code_clean) >= 9 else ""
                if c9:
                    entry2024 = self.by_short2024.get(c9) or self.by_code2024.get(c9 + "000")
            elif level == 5 and len(code_clean) == 12:
                entry2024 = self.by_code2024.get(code_clean)

        if entry2024 is not None and entry2024.level == level:
            final_code = entry2024.code_short
            if entry2024.name == name_clean:
                return "VERIFIED_EXACT", final_code, entry2024.name, {}
            if nrm and norm_zh_name(entry2024.name) == nrm:
                return (
                    "VERIFIED_NAME_NORMALIZED",
                    final_code,
                    entry2024.name,
                    {"raw_name": name_clean, "auth_name": entry2024.name},
                )
            # If code points to a completely different name, verify whether name matches another entry
            # under the same parent township/county (stale/recycled code) vs true rename.
            return (
                "RENAMED_IN_AUTHORITY",
                final_code,
                entry2024.name,
                {"raw_name": name_clean, "auth_name": entry2024.name},
            )

        # 2. Match by name under township (for ADM5) or county (for ADM4/ADM5) in NBS 2024
        if level == 5 and township_code9 and len(township_code9) == 9 and nrm:
            t12 = township_code9 + "000"
            exact_hits = [e for e in self.by_parent_exact.get((t12, name_clean), []) if e.level == 5]
            if len(exact_hits) == 1:
                h = exact_hits[0]
                return (
                    "CODE_REMAPPED_BY_NAME",
                    h.code_short,
                    h.name,
                    {"raw_code": code_clean, "auth_code": h.code_short, "match": "township_exact"},
                )
            norm_hits = [e for e in self.by_parent_norm.get((t12, nrm), []) if e.level == 5]
            if len(norm_hits) == 1:
                h = norm_hits[0]
                return (
                    "CODE_REMAPPED_BY_NAME",
                    h.code_short,
                    h.name,
                    {"raw_code": code_clean, "auth_code": h.code_short, "raw_name": name_clean, "auth_name": h.name, "match": "township_norm"},
                )
            loose = norm_zh_name_loose(name_clean)
            if loose:
                loose_hits = [e for e in self.by_parent_loose.get((t12, loose), []) if e.level == 5]
                if len(loose_hits) == 1:
                    h = loose_hits[0]
                    return (
                        "CODE_REMAPPED_BY_NAME",
                        h.code_short,
                        h.name,
                        {"raw_code": code_clean, "auth_code": h.code_short, "raw_name": name_clean, "auth_name": h.name, "match": "township_loose"},
                    )

        if county_code6 and len(county_code6) == 6 and nrm:
            c_hits = [e for e in self.by_county_norm.get((county_code6, nrm), []) if e.level == level]
            if len(c_hits) == 1:
                h = c_hits[0]
                return (
                    "CODE_REMAPPED_BY_NAME",
                    h.code_short,
                    h.name,
                    {"raw_code": code_clean, "auth_code": h.code_short, "raw_name": name_clean, "auth_name": h.name, "match": "county_norm"},
                )
            # Fallback for municipalities or county-adjusted districts (e.g. 撤县设区): search province level if unique
        if nrm:
            p_hits = self.by_prov_norm.get((level, nrm), [])
            if len(p_hits) == 1:
                h = p_hits[0]
                return (
                    "CODE_REMAPPED_BY_NAME",
                    h.code_short,
                    h.name,
                    {"raw_code": code_clean, "auth_code": h.code_short, "raw_name": name_clean, "auth_name": h.name, "match": "prov_unique"},
                )

        # 3. Check historical NBS (2010..2023) -> abolished or merged
        hist_entry: Optional[NbsEntry] = None
        if code_clean.isdigit():
            if level == 4 and len(code_clean) >= 9:
                hist_entry = self.hist_by_short.get(code_clean[:9]) or self.hist_by_code.get(code_clean[:9] + "000")
            elif level == 5 and len(code_clean) == 12:
                hist_entry = self.hist_by_code.get(code_clean)
        if hist_entry is not None and hist_entry.level == level:
            return (
                "ABOLISHED_OR_MERGED",
                hist_entry.code_short,
                name_clean or hist_entry.name,
                {"last_seen_year": hist_entry.year, "hist_name": hist_entry.name, "raw_name": name_clean},
            )

        if county_code6 and len(county_code6) == 6 and nrm:
            h_hits = [e for e in self.hist_by_county_norm.get((county_code6, nrm), []) if e.level == level]
            if h_hits:
                h = h_hits[0]
                return (
                    "ABOLISHED_OR_MERGED",
                    code_clean if (code_clean.isdigit() and len(code_clean) in (9, 12)) else h.code_short,
                    name_clean or h.name,
                    {"last_seen_year": h.year, "hist_code": h.code_short, "hist_name": h.name},
                )

        # 4. Unverified or invalid record (retained in spatial partition, reported in audit)
        return (
            "INVALID_OR_UNVERIFIED",
            code_clean,
            name_clean,
            {"raw_code": code_clean, "raw_name": name_clean},
        )
