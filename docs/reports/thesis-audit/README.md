# 论文统计审计产物（thesis-audit）

本目录是 2026-11 / 12 论文数据统计与核验的提交副本。源工作目录为
`E:\dachaung\2026-11-28\thesis-audit`（仓库外），这里只保留报告、汇总 JSON、归因 JSON
和对应脚本；原始明细 CSV、运行日志、ledger 载荷和含 PII 的抽查文件未纳入。

## 时点口径

三批数字对应不同时间点，**不要混用**：

| 时点 | 文件数 | 按 MD5 去重 | 对应产物 |
|---|---:|---:|---|
| 2026-11-28/29 初版 | 2,705 | 1,864 | `combined_summary.json`、`thesis_batch_report.json` |
| 2026-12-05 补解压前 | 3,214 | 1,999 | `thesis_recheck_20261205.json`、`duplicate_groups_summary.json`、`source_attribution*.json`、`data_dirs_detail.json`、`attribution_breakdown_by_dir.json` |
| 2026-12-05 补解压后（当前） | **3,313** | **2,098** | `extract_master3_report.json`；`thesis-data-audit.md` §15 |

补解压的是 `硕士3.zip` 中缺失的 99 篇，新增 462,099,239 B。历史 JSON 保留原值，
**没有回溯重算**；需要当前规模时以 `extract_master3_report.json` 和报告 §15 为准。

## 文件

- `thesis-data-audit.md`：完整审计报告（含 §14 补解压前、§15 补解压后）。
- `combined_summary.json`：2,705 / 1,864 初版汇总。
- `thesis_batch_report.json`：2,705 / 1,864 批次统计与 433 行 manifest 摘要。
- `thesis_recheck_20261205.json`：3,214 / 1,999 补解压前复核。
- `duplicate_groups_summary.json`：3,214 / 1,999 去重汇总（1,064 组、1,215 副本）。
- `extract_master3_report.json`：补解压 99 篇的前后计数与校验。
- `source_attribution.json`：王 13 ZIP 与另一来源的紧凑归因表（补解压前）。
- `source_attribution_summary.json`：归因全量指标（补解压前）。
- `data_dirs_detail.json`：data 各目录文件数与去重篇数（补解压前）。
- `attribution_breakdown_by_dir.json`：净唯一/重叠/王唯一的目录分布（补解压前）。
- 脚本：`recheck_thesis.py`、`list_duplicate_groups.py`、`build_source_contribution.py`、
  `attribute_wang_archives.py`、`extract_master3.py`、`build_thesis_batch.py`、
  `prepare_thesis_ingest.py`、`qc_pilot.py`。

归因 CSV 已按新规转换为 JSON，原 CSV 没有复制：

- `source_attribution.csv` → `source_attribution.json`
- `source_attribution_summary.csv` → `source_attribution_summary.json`
- `data_dirs_detail.csv` → `data_dirs_detail.json`
- `attribution_breakdown_by_dir.csv` → `attribution_breakdown_by_dir.json`

## 明确排除

- `pilot_qc_report.json`、`pilot_30_samples.txt`：含真实姓名与 PII，禁止入库。
- `_run_*.json`、`_tx_*.json`、`_result_*.json`：ledger 载荷，不属于本目录。
- 原始明细 CSV（`dedup_content.csv`、`year_backfill.csv`、`duplicate_groups.csv`、
  `collisions.csv`、`wang_*.csv` 等）、日志、PDF、训练数据/脚本、DVC 元数据、`ml/runs/`。
- 报告中的明细 CSV 链接指向源审计目录；本提交只保留汇总 JSON 与归因 JSON。

## 复现说明

脚本保留当时的绝对路径（源审计目录、`E:\大创论文\data`、`E:\大创论文\王`），
用于追溯当时的运行方式；直接在仓库副本中运行前需要先改路径。所有统计口径以
`thesis-data-audit.md` 和本目录 JSON 为准，历史时点不重算。
