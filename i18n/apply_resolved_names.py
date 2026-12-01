#!/usr/bin/env python3
"""
Inject verified/resolved `zh` and `en` names from `terrabound_i18n.db`
(`resolved_names`) into a Schema 1 GeoJSON (`adm0`..`adm4`) before building
`.fgb` / LOD files, ensuring built-in `.fgb` names use the audited dictionary.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from geojson_stream import features as geojson_features

DEFAULT_DB = ROOT / "data" / "i18n_work" / "terrabound_i18n.db"
DEFAULT_INPUT = ROOT / "temp" / "stitched_global_latest.geojson"


def _resolve_builder_cmd() -> list[str]:
    env_builder = os.environ.get("TERRABOUND_BUILDER")
    if env_builder:
        p = Path(env_builder).expanduser().resolve()
        if p.suffix == ".py":
            return [sys.executable, str(p)]
        return [str(p)]
    which_bin = shutil.which("terrabound-FGBbuilder")
    if which_bin:
        return [which_bin]
    for sibling in ("TerraBound", "terrabound"):
        wrapper = ROOT.parent / sibling / "tools" / "run_builder.py"
        if wrapper.is_file():
            return [sys.executable, str(wrapper)]
    raise FileNotFoundError(
        "Cannot locate terrabound-FGBbuilder. Set TERRABOUND_BUILDER, add terrabound-FGBbuilder to PATH, "
        "or place the TerraBound repo alongside TerraBound-Data."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--input", type=Path, default=None, help="Optional Schema 1 GeoJSON to update")
    parser.add_argument("--output", type=Path, default=None, help="Output GeoJSON path (defaults to --input)")
    parser.add_argument(
        "--lod-dir",
        type=Path,
        default=None,
        help="Optional directory of compiled boundaries.fgb and boundaries_l0..l2.fgb files to refresh in-place without re-simplifying geometry",
    )
    args = parser.parse_args()

    conn = sqlite3.connect(str(args.db))
    zh_map: dict[str, str] = {}
    en_map: dict[str, str] = {}
    for sid, lc, val in conn.execute(
        "SELECT stable_id, lang_code, final_name FROM resolved_names WHERE lang_code IN ('zh', 'en')"
    ):
        if val and str(val).strip():
            if lc == "zh":
                zh_map[sid] = str(val).strip()
            elif lc == "en":
                en_map[sid] = str(val).strip()
    conn.close()
    print(f"Loaded resolved names: zh={len(zh_map)}, en={len(en_map)}")

    gj_input = args.input if args.input is not None else (None if args.lod_dir else DEFAULT_INPUT)
    gj_output = args.output or gj_input

    if gj_input is not None:
        gj_output.parent.mkdir(parents=True, exist_ok=True)
        staged = None
        count = 0
        updated_units = 0
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=gj_output.parent, delete=False
            ) as out:
                staged = out.name
                out.write('{"type":"FeatureCollection","features":[')
                for feat in geojson_features(gj_input):
                    props = feat.get("properties") or {}
                    for lvl in ("adm0", "adm1", "adm2", "adm3", "adm4"):
                        unit = props.get(lvl)
                        if not isinstance(unit, dict):
                            continue
                        sid = unit.get("stable_id")
                        if not sid:
                            continue
                        name_obj = unit.setdefault("name", {})
                        changed = False
                        if sid in zh_map and name_obj.get("zh") != zh_map[sid]:
                            name_obj["zh"] = zh_map[sid]
                            changed = True
                        if sid in en_map and name_obj.get("en") != en_map[sid]:
                            name_obj["en"] = en_map[sid]
                            changed = True
                        if changed:
                            updated_units += 1
                    if count > 0:
                        out.write(",")
                    out.write("\n" + json.dumps(feat, ensure_ascii=False, allow_nan=False))
                    count += 1
                out.write("]}")
                out.flush()
                os.fsync(out.fileno())
            os.replace(staged, gj_output)
        finally:
            if staged and os.path.exists(staged):
                os.unlink(staged)
        print(f"Injected verified names into {count} features ({updated_units} unit updates) -> {gj_output}")

    if args.lod_dir is not None:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import prepare_release_languages as prl

        dirty_tiers: list[Path] = []
        for fname in ("boundaries.fgb", "boundaries_l2.fgb", "boundaries_l1.fgb", "boundaries_l0.fgb"):
            tier_path = args.lod_dir / fname
            if not tier_path.is_file():
                continue
            has_diff = False
            for props in prl.metadata(tier_path):
                for lvl in ("adm0", "adm1", "adm2", "adm3", "adm4"):
                    unit = props.get(lvl)
                    if not isinstance(unit, dict):
                        continue
                    sid = unit.get("stable_id")
                    if not sid:
                        continue
                    nm = unit.get("name") or {}
                    if (sid in zh_map and nm.get("zh") != zh_map[sid]) or (
                        sid in en_map and nm.get("en") != en_map[sid]
                    ):
                        has_diff = True
                        break
                if has_diff:
                    break
            if has_diff:
                dirty_tiers.append(tier_path)
            else:
                print(f"Tier {tier_path} is already up-to-date (0 name diffs); skipping.")

        if dirty_tiers:
            with tempfile.TemporaryDirectory() as tmp:
                names_json = Path(tmp) / "resolved_zh_en.json"
                names_json.write_text(
                    json.dumps({"zh": zh_map, "en": en_map}, ensure_ascii=False),
                    encoding="utf-8",
                )
                builder_cmd = _resolve_builder_cmd()
                for tier_path in dirty_tiers:
                    cmd = [
                        *builder_cmd,
                        "--input",
                        str(tier_path),
                        "--output",
                        str(tier_path),
                        "--refresh-names",
                        str(names_json),
                    ]
                    subprocess.run(cmd, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
