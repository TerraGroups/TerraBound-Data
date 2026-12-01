"""Generic overlay adapter interface and auto-discovery registry."""
from __future__ import annotations

import importlib
from pathlib import Path
import pkgutil
from typing import Optional


class OverlayAdapter:
    """Base adapter for custom GeoJSON overlays; country-specific rules live in dedicated adapter modules."""

    name: str = "default"
    country_codes: tuple[str, ...] = ()

    def should_skip_feature(self, props: dict, geometry: dict) -> bool:
        geom_type = (geometry or {}).get("type")
        return geom_type in ("LineString", "MultiLineString", "Point", "MultiPoint")

    def normalize_code(self, raw_code: str, level: str) -> str:
        return str(raw_code).strip()

    def default_township_scheme(self, base_scheme: str) -> str:
        return base_scheme

    def is_province_level_city(
        self, code: str, province_code: Optional[str], props: dict
    ) -> bool:
        """Return True if a record in a `city` layer represents a top-level ADM1 municipality/region."""
        return bool(province_code and code == province_code)

    def infer_parents(
        self, code: str, props: dict, level: str, strategy_cfg: dict
    ) -> tuple[Optional[str], Optional[str]]:
        prov_len = strategy_cfg.get("province_prefix_len")
        city_len = strategy_cfg.get("city_prefix_len")
        pad_char = strategy_cfg.get("pad_char", "0")
        target_len = strategy_cfg.get("code_length", len(code))
        if level == "city" and prov_len:
            return code[:prov_len].ljust(target_len, pad_char), None
        if level == "district":
            prov = code[:prov_len].ljust(target_len, pad_char) if prov_len else None
            city = code[:city_len].ljust(target_len, pad_char) if city_len else None
            return prov, city
        return None, None

    def infer_township_parents(
        self, code: str, props: dict, strategy_cfg: dict
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        prov_len = strategy_cfg.get("province_prefix_len")
        city_len = strategy_cfg.get("city_prefix_len")
        dist_len = strategy_cfg.get("district_prefix_len")
        pad_char = strategy_cfg.get("pad_char", "0")
        parent_len = strategy_cfg.get("code_length", dist_len or 6)
        prov = code[:prov_len].ljust(parent_len, pad_char) if prov_len and len(code) >= prov_len else None
        city = code[:city_len].ljust(parent_len, pad_char) if city_len and len(code) >= city_len else None
        dist = code[:dist_len].ljust(parent_len, pad_char) if dist_len and len(code) >= dist_len else None
        return prov, city, dist

    def normalize_match_name(self, name: str, level: str) -> str:
        return " ".join(str(name).strip().lower().split())

    def fallback_english_name(self, local_name: str, level: str) -> str:
        return ""

    def builtin_provinces(self) -> dict[str, dict]:
        """Optional fallback ADM1 dictionary when layers.province was not downloaded."""
        return {}

    def describe_partial_layer_impacts(
        self, available: set[str], missing: set[str]
    ) -> list[str]:
        """Human-readable impact descriptions when configured layers are missing."""
        impacts: list[str] = []
        if "township" in missing:
            impacts.append(
                "Missing 'township' (ADM4): street/township precision is unavailable; resolution stops at ADM3/ADM2/ADM1."
            )
        if "district" in missing and "township" not in available:
            deepest = "ADM2 (city)" if "city" in available else "ADM1 (province)"
            impacts.append(
                f"Missing 'district' (ADM3): county/district precision is unavailable; finest resolution degrades to {deepest}."
            )
        if "city" in missing and ("district" in available or "township" in available):
            impacts.append(
                "Missing 'city' (ADM2): intermediate prefecture/city level will be null unless inline city_code/city_name fields or WOF enrichment provide it."
            )
        if "province" in missing and available != {"province"}:
            if self.builtin_provinces():
                impacts.append(
                    f"Missing 'province' (ADM1): adapter '{self.name}' will populate ADM1 names/codes from its built-in reference table, and --policy-mask auto will union lower-level polygons instead (slightly slower)."
                )
            else:
                impacts.append(
                    "Missing 'province' (ADM1): ADM1 will be null unless inline province_code/province_name fields or --wof-source spatial enrichment provide it, and --policy-mask auto will union lower-level polygons."
                )
        return impacts


_REGISTRY: dict[str, type[OverlayAdapter]] = {"default": OverlayAdapter}
_COUNTRY_REGISTRY: dict[str, type[OverlayAdapter]] = {}
_DISCOVERED = False


def _discover_adapters() -> None:
    global _DISCOVERED
    if _DISCOVERED:
        return
    package_dir = Path(__file__).resolve().parent
    for module_info in pkgutil.iter_modules([str(package_dir)]):
        if module_info.name.startswith("_"):
            continue
        module = importlib.import_module(f"{__package__}.{module_info.name}")
        for attr in vars(module).values():
            if (
                isinstance(attr, type)
                and issubclass(attr, OverlayAdapter)
                and attr is not OverlayAdapter
                and getattr(attr, "name", None)
            ):
                _REGISTRY[attr.name] = attr
                for cc in getattr(attr, "country_codes", ()):
                    _COUNTRY_REGISTRY[str(cc).upper()] = attr
    _DISCOVERED = True


def get_adapter(name: Optional[str] = None, country_code: Optional[str] = None) -> OverlayAdapter:
    """Resolve an adapter by explicit name or ISO2 country_code; defaults to generic OverlayAdapter."""
    _discover_adapters()
    if name is not None and str(name).strip():
        key = str(name).strip()
        cls = _REGISTRY.get(key)
        if cls is None:
            available = ", ".join(sorted(_REGISTRY))
            raise ValueError(f"Unknown overlay adapter {key!r} (available: {available})")
        return cls()
    if country_code:
        cls = _COUNTRY_REGISTRY.get(str(country_code).upper().strip())
        if cls is not None:
            return cls()
    return OverlayAdapter()


def available_adapters() -> list[str]:
    _discover_adapters()
    return sorted(_REGISTRY)
