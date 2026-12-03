#!/usr/bin/env python3
"""
Upgrade `zh-hk` entries in `terrabound_i18n.db` that currently rely on
`transliteration` / `english_fallback` / `local_fallback` by converting
authoritative `zh` names via OpenCC (`s2hk`, Apache-2.0).
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

try:
    import opencc as _opencc
except Exception:
    _opencc = None

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "i18n"))
from db_manager import (
    open_db,
    resolve_all,
    sync_config_to_db,
    upsert_translation,
    utc_now,
)

DEFAULT_DB = ROOT / "data" / "i18n_work" / "terrabound_i18n.db"
DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.json")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()

    if _opencc is None:
        print(
            "[SKIP] `opencc` is not installed (`pip install opencc` or `opencc-python-reimplemented`); "
            "skipping zh-hk s2hk upgrade.",
            flush=True,
        )
        return

    cc = _opencc.OpenCC("s2hk")
    conn = open_db(args.db)
    try:
        _, lang_rules = sync_config_to_db(conn, args.config)
        resolve_all(conn)
        now = utc_now()

        zh_auth = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT stable_id, final_name FROM resolved_names "
                "WHERE lang_code = 'zh' AND chosen_source NOT IN ('transliteration', 'english_fallback', 'local_fallback')"
            )
        }
        targets = conn.execute(
            "SELECT stable_id FROM resolved_names "
            "WHERE lang_code = 'zh-hk' AND chosen_source IN ('transliteration', 'english_fallback', 'local_fallback')"
        ).fetchall()

        upgraded = 0
        with conn:
            for (sid,) in targets:
                zh_name = zh_auth.get(sid)
                if not zh_name:
                    continue
                hk_name = cc.convert(zh_name)
                if not hk_name:
                    continue
                # Replace inferior phonetic transliteration so opencc_s2hk is cleanly selected
                conn.execute(
                    "DELETE FROM translations WHERE stable_id = ? AND lang_code = 'zh-hk' AND source_code = 'transliteration'",
                    (sid,),
                )
                upsert_translation(
                    conn,
                    sid,
                    "zh-hk",
                    "transliteration",
                    hk_name,
                    lang_rules,
                    now,
                    rule_id="opencc_s2hk",
                    input_text=zh_name,
                )
                upgraded += 1
        resolve_all(conn)
        print(f"Upgraded {upgraded} zh-hk entries via OpenCC s2hk.", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
