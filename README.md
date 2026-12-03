# TerraBound Data Pipelines (`TerraBound-Data`)

**English** | [简体中文](README.zh.md) | [Documentation Site](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/)

Offline data acquisition, boundary stitching, permissive polygon backfill, and multi-language dictionary (`i18n`) pipelines for **[TerraBound](https://github.com/TerraGroups/TerraBound)**.

## Quickstart

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## Documentation (Single Source of Truth)

All detailed ETL commands, Tianditu authoritative China overlay replacement steps, `i18n` pipeline guides, and upstream license matrices live in the unified documentation site:

- [Data Pipelines Overview](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/overview/)
- [ETL & Boundary Stitching (`etl/`)](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/etl-boundaries/)
- [Multi-Language Dictionaries (`i18n/`)](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/i18n-dictionaries/)
- [ADM0 Country Metadata (`i18n/build_adm0_meta.py`)](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/adm0-metadata/)
- [Data Provenance & Licensing](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/provenance-license/)

## License

- All scripts in this repository are licensed under the [MIT License](LICENSE).
- Upstream datasets carry their own licenses—review the [Data Provenance & Licensing](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/provenance-license/) guide before redistributing compiled `.fgb` or `i18n` bundles.
