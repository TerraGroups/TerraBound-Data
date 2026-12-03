#!/usr/bin/env python3
"""
Generate language-independent adm0 (country/territory) metadata sidecar:
  data/meta/adm0_meta.json

Data sources (zero ODbL risk):
  - GeoNames countryInfo.txt (CC BY 4.0): ISO2/ISO3/numeric, continent, currency,
    TLD, E.164 calling code, postal code format & regex
  - ITU-T E.164 fixes for territories missing or unnormalized in countryInfo.txt
    (e.g., Kosovo +383, Antarctica +672, NANP multi-area-code normalization)
  - Unicode Regional Indicator Symbols for zero-external-link flag_emoji
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / "data/meta/adm0_meta.json"
GEONAMES_COUNTRY_INFO_URL = "https://download.geonames.org/export/dump/countryInfo.txt"
HEADERS = {"User-Agent": "TerraBound-Adm0MetaBuilder/1.0 (https://github.com/TerraBound)"}

# ITU-T E.164 calling codes missing from GeoNames countryInfo.txt
CALLING_CODE_FALLBACKS: dict[str, str] = {
    "XK": "+383",  # Kosovo
    "AQ": "+672",  # Antarctica
    "BV": "+47",   # Bouvet Island (Norway)
    "GS": "+500",  # South Georgia & South Sandwich Islands
    "HM": "+672",  # Heard Island & McDonald Islands
    "TF": "+262",  # French Southern Territories
    "UM": "+1",    # U.S. Minor Outlying Islands
    "PN": "+64",   # Pitcairn Islands
}

# Real-world postal code corrections: Hong Kong & Macau do not use postal codes
NO_POSTAL_CODE_ISO2 = {"HK", "MO"}

# TerraBound legacy/WOF stable_id aliases -> canonical ISO2 in countryInfo.txt
TERRABOUND_ID_ALIASES: dict[str, str] = {
    "COUNTRY_KO": "XK",  # Kosovo (WOF uses KO in some datasets)
    "COUNTRY_XZ": "CC",  # Cocos (Keeling) Islands (WOF synthetic code)
}

# Non-ISO Who's On First synthetic adm0 entities included in global WOF builds
WOF_SYNTHETIC_ADM0: dict[str, dict[str, Any]] = {
    "COUNTRY_UN": {
        "iso2": None,
        "iso3": None,
        "iso_numeric": None,
        "calling_code": None,
        "flag_emoji": "🇺🇳",
        "currency": None,
        "continent": None,
        "tld": None,
        "postal_format": None,
        "postal_regex": None,
    },
    "COUNTRY_XS": {
        "iso2": None,
        "iso3": None,
        "iso_numeric": None,
        "calling_code": "+252",
        "flag_emoji": None,
        "currency": "SOS",
        "continent": "AF",
        "tld": None,
        "postal_format": None,
        "postal_regex": None,
    },
    "COUNTRY_XX": {
        "iso2": None,
        "iso3": None,
        "iso_numeric": None,
        "calling_code": None,
        "flag_emoji": None,
        "currency": None,
        "continent": "AS",
        "tld": None,
        "postal_format": None,
        "postal_regex": None,
    },
    "COUNTRY_XY": {
        "iso2": None,
        "iso3": None,
        "iso_numeric": None,
        "calling_code": "+61",
        "flag_emoji": "🇦🇺",
        "currency": "AUD",
        "continent": "OC",
        "tld": ".au",
        "postal_format": None,
        "postal_regex": None,
    },
}


def iso2_to_flag_emoji(iso2: str) -> str | None:
    code = iso2.strip().upper()
    if len(code) != 2 or not code.isalpha() or not code.isascii():
        return None
    return "".join(chr(0x1F1E6 + ord(ch) - ord("A")) for ch in code)


def normalize_calling_code(raw_phone: str, iso2: str) -> tuple[str | None, list[str]]:
    """Normalize GeoNames phone field into (primary_e164, all_e164_codes)."""
    s = (raw_phone or "").strip()
    if not s:
        fb = CALLING_CODE_FALLBACKS.get(iso2)
        return (fb, [fb]) if fb else (None, [])

    # Handle multi-code strings like "+1-809 and 1-829" or "1-787 and 1-939"
    parts = [p.strip().lstrip("+") for p in re.split(r"\s+and\s+|,|/", s) if p.strip()]
    codes: list[str] = []
    for p in parts:
        cleaned = re.sub(r"[^0-9\-]", "", p)
        if cleaned:
            codes.append("+" + cleaned)

    if not codes:
        fb = CALLING_CODE_FALLBACKS.get(iso2)
        return (fb, [fb]) if fb else (None, [])

    # If multiple NANP codes (e.g. +1-809, +1-829), primary is +1
    if len(codes) > 1 and all(c.startswith("+1-") for c in codes):
        return "+1", codes
    return codes[0], codes


def validate_regex(pattern: str) -> str | None:
    p = (pattern or "").strip()
    if not p:
        return None
    try:
        re.compile(p)
        return p
    except re.error:
        return None


def fetch_country_info(url: str = GEONAMES_COUNTRY_INFO_URL) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8")


def build_adm0_meta(country_info_text: str) -> dict[str, Any]:
    by_iso2: dict[str, dict[str, Any]] = {}

    for line in country_info_text.splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 16:
            continue
        iso2 = cols[0].strip().upper()
        if len(iso2) != 2 or not iso2.isalpha():
            continue

        iso3 = cols[1].strip().upper() or None
        iso_num_raw = cols[2].strip()
        iso_numeric = iso_num_raw.zfill(3) if iso_num_raw.isdigit() and int(iso_num_raw) > 0 else None
        continent = cols[8].strip().upper() or None
        tld = cols[9].strip().lower() or None
        currency = cols[10].strip().upper() or None
        primary_phone, all_phones = normalize_calling_code(cols[12], iso2)

        if iso2 in NO_POSTAL_CODE_ISO2:
            postal_format = None
            postal_regex = None
        else:
            postal_format = cols[13].strip() or None
            postal_regex = validate_regex(cols[14])

        entry: dict[str, Any] = {
            "iso2": iso2,
            "iso3": iso3,
            "iso_numeric": iso_numeric,
            "calling_code": primary_phone,
            "flag_emoji": iso2_to_flag_emoji(iso2),
            "currency": currency,
            "continent": continent,
            "tld": tld,
            "postal_format": postal_format,
            "postal_regex": postal_regex,
        }
        if len(all_phones) > 1:
            entry["calling_codes"] = all_phones

        by_iso2[iso2] = entry

    adm0: dict[str, dict[str, Any]] = {}
    for iso2 in sorted(by_iso2):
        adm0[f"COUNTRY_{iso2}"] = by_iso2[iso2]

    # Add TerraBound WOF synthetic/legacy stable_id aliases if their canonical ISO2 exists
    for alias_sid, canonical_iso2 in sorted(TERRABOUND_ID_ALIASES.items()):
        if alias_sid not in adm0 and canonical_iso2 in by_iso2:
            adm0[alias_sid] = dict(by_iso2[canonical_iso2])

    # Add non-ISO WOF synthetic entities (UN Neutral Zone, Somaliland, Siachen Glacier, Ashmore & Cartier)
    for syn_sid, syn_entry in sorted(WOF_SYNTHETIC_ADM0.items()):
        if syn_sid not in adm0:
            adm0[syn_sid] = dict(syn_entry)

    return {
        "schema_version": 1,
        "identity_schema": 1,
        "source": "GeoNames countryInfo.txt (CC BY 4.0) + ITU-T E.164",
        "license": "CC-BY-4.0",
        "adm0": dict(sorted(adm0.items())),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build TerraBound data/meta/adm0_meta.json")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="Output JSON path")
    parser.add_argument("--input-file", type=Path, default=None, help="Optional local countryInfo.txt path")
    args = parser.parse_args()

    text = args.input_file.read_text(encoding="utf-8") if args.input_file else fetch_country_info()
    payload = build_adm0_meta(text)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(payload['adm0'])} adm0 metadata entries -> {args.output} ({args.output.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
