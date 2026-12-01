# Contributing to TerraBound-Data

Thank you for your interest in contributing to **TerraBound-Data**!

## Development Setup

### Prerequisites
- **Python 3.11+**

### Installing Dependencies and Running Tests

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## Contribution Guidelines

1. **Schema 1 Contract**: All ETL outputs must conform to TerraBound Schema 1 GeoJSON (`EPSG:4326`, closed 2D `Polygon`/`MultiPolygon` geometries, split across `±180°`).
2. **License & Provenance Hygiene**:
   - Do **not** commit raw third-party datasets, `.fgb` files, SQLite `.db` files, or generated `i18n` packs into this repository.
   - Any new upstream source must document its license and attribution in the [Data Provenance & Licensing](https://terragroups.github.io/TerraBound-Docs/docs/data-pipelines/provenance-license/) guide in `TerraBound-Docs`.
   - ODbL / Share-Alike sources must remain opt-in (disabled by default) so permissive-only commercial builds stay clean.
3. **Tests**: Add offline unit/regression tests in [`tests/test_pipeline.py`](tests/test_pipeline.py) without requiring live network access.
4. **Pull Requests**: Keep PRs focused and verify `python -m unittest discover -s tests -v` passes before opening a PR.
