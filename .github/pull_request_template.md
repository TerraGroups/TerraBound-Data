## Summary

<!-- Briefly describe what changed and why. -->

## Type of Change

- [ ] ETL / boundary acquisition or stitching
- [ ] Multi-language (`i18n`) pipeline
- [ ] Provenance / license compliance documentation
- [ ] Bug fix / tests / CI

## Checklist

- [ ] `python -m unittest discover -s tests -v` passes locally
- [ ] No raw third-party datasets, `.fgb`, `.db`, or generated artifacts are staged
- [ ] Any new upstream source is documented in `TerraBound-Docs` (`content/docs/data-pipelines/provenance-license.md` and `provenance-license.zh.md`)
- [ ] ODbL / Share-Alike sources remain opt-in (disabled by default)
