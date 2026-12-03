# TerraBound 数据采集与构建流水线（`TerraBound-Data`）

[English](README.md) | **简体中文** | [在线文档站](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/)

**[辨疆（TerraBound）](https://github.com/TerraGroups/TerraBound)** 的独立数据准备与多语言词典构建项目，负责上游边界数据采集、宽松源补洞、政策掩膜缝合与多语言词典（`i18n`）构建。

## 快速开始

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

## 完整文档（统一文档站）

详细命令参数、天地图中国省市县权威图层替换指引、多语言词典数仓配置与上游许可证合规矩阵均统一维护在在线文档站：

- [数据流水线总览](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/overview/)
- [边界采集与拓扑缝合（`etl/`）](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/etl-boundaries/)
- [多语言词典构建（`i18n/`）](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/i18n-dictionaries/)
- [国家级基础元数据（`i18n/build_adm0_meta.py`）](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/adm0-metadata/)
- [数据来源与许可合规](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/provenance-license/)

## 许可说明

- 本仓库所有脚本代码采用 [MIT 许可](LICENSE)。
- 上游数据集各自受其原始协议约束，对外分发编译产物前请阅读 [数据来源与许可合规](https://terragroups.github.io/TerraBound-Docs/zh/docs/data-pipelines/provenance-license/)。
