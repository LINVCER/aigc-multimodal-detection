# 真实论文数据入库使用规范（W1–2 人类锚点）

> 2026-12 · 配套脚本 `ml/datasets/text/ingest_thesis.py` · 上游方案 `docs/reports/dataset-plan/dataset-build-plan.md` §2 L0
> 适用：把真实学位论文做成「人类锚点训练样本」与「真论文假阳评测集 eval_real_thesis」。

## 1. 来源与授权

| 来源 | 可否使用 | 要求 |
|---|---|---|
| 合作高校 / 导师课题组批量提供 | ✅ 首选 | 签书面授权，写明「用于 AI 检测模型训练与评测」 |
| 作者本人授权（团队成员、校友） | ✅ | 留授权记录（截图或签字件），本科论文主要靠这条 |
| 高校机构知识库开放全文 | ⚠️ 逐个确认 | 该库许可允许训练用途才收，许可原文存档 |
| 开放获取学术文本（预印本、OA 期刊） | ⚠️ 仅作补充 | 不是学位论文，`source` 列单独标注，不计入 3000 篇 |
| 知网 / 万方等商业库批量下载或爬取 | ❌ 禁止 | 违反平台条款，版权归作者 |

每篇论文都要能在清单里追溯到授权记录，追溯不到的不入库。

## 2. 入库条件

- **年份 ≤ 2022**（ChatGPT 之前）。清单没有年份的默认跳过，不要为了凑数加 `--allow-missing-year`。
- **原生电子版**（DOCX 优先，其次可选中文字的 PDF）。扫描版抽不出字或 OCR 错字多，会把误报率测歪，不收。
- 2018–2022 的论文很多过过降重工具，**仍标人类**；知道经过降重的在清单 `note` 列注明，便于分开统计。
- 场景按学位填：`academic_bachelor` / `academic_master` / `academic_phd`，目标配比本科 40%、硕士 30%、博士 10%，其余场景走其它来源。

## 3. 目录与训练 / 评测切分

同一篇论文**不能既进训练又进评测**，否则真论文误报率会被测低。先在文件层面分目录：

```
ml/datasets/text/raw/thesis/
├── manifest.csv
├── eval/     约 500 篇 → eval_real_thesis（只评不训）
└── train/    约 2500 篇 → 人类锚点训练样本
```

- **按学校整组留出**：评测集里的学校不出现在训练集，评测才能反映没见过的院校写法。
- 评测集也要覆盖三个学位、文理工各学科，不要只挑一个学校。

## 4. 清单 manifest.csv

| 列 | 必填 | 说明 |
|---|---|---|
| file | ✅ | 相对 `--in` 的路径或文件名；有同名文件时必须写相对路径，否则这几篇都匹配不到清单、按缺年份跳过 |
| scenario | ✅ | 见 §2 |
| year | ✅ | 答辩或提交年份，`2021`、`2021-06` 均可 |
| names | ✅ | 作者、导师姓名，`;` 分隔，用于正文打码。脚本会从封面「作者：」「指导教师：」等字段自动补抽，但各校封面格式不一，不能代替手填 |
| school | ✅ | 用于按学校切分 §3，不进样本正文 |
| discipline | 建议 | 学科，用于分学科统计误报率 |
| source | ✅ | 来源类型，对应 §1 |
| license | ✅ | 授权记录编号 |
| note | 可选 | 降重等特殊情况 |

脚本只读 `file / scenario / year / names` 四列，其余列给人工追溯与切分用。

## 5. 执行

```bash
pip install pymupdf python-docx

# 评测集
python -m ml.datasets.text.ingest_thesis --in ml/datasets/text/raw/thesis/eval \
  --manifest ml/datasets/text/raw/thesis/manifest.csv \
  --out ml/datasets/text/data/evalsets/eval_real_thesis.jsonl

# 训练用人类样本：每篇抽 10 段，按章节分层，交给 build_dataset --sources custom 划分
python -m ml.datasets.text.ingest_thesis --in ml/datasets/text/raw/thesis/train \
  --manifest ml/datasets/text/raw/thesis/manifest.csv \
  --out ml/datasets/text/raw/custom/thesis_human.jsonl --as-train --max-paras-per-doc 10
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--max-year` | 2022 | 晚于该年份的跳过 |
| `--allow-missing-year` | 关 | 缺年份默认跳过 |
| `--min-zh-ratio` | 0.5 | 汉字 /（汉字 + 拉丁字母）低于此值的段排除（英文摘要等），数字和公式不计 |
| `--max-paras-per-doc` | 0（不限） | 训练集建议 10；按章节分层随机抽，不是取前 N 段 |
| `--seed` | 42 | 抽样种子，同一篇重跑结果一致 |
| `--allow-missing-names` | 关 | 清单和封面都拿不到姓名时默认整篇跳过（无法打码） |
| `--max-ocr-noise` | 1.0 | 每 100 字 OCR 噪声命中数（汉字间空格、拆开的数字字母、扫描错字）超过即排除该段 |
| `--max-doc-noise-ratio` | 0.3 | 噪声段占正文段比例达到该值时整篇跳过 |
| `--max-doc-exclude-ratio` | 0.9 | 排除段占全篇段数比例达到该值时整篇跳过（扫描件、解析失败、正文区间判错） |
| `--warn-back-matter-ratio` | 0.5 | `back_matter` 占全篇比例达到该值时标 `suspect_early_end`，由 §6.1 批次关口拦 |

评测集不限段数，整篇入库，便于按篇统计误报率。

脚本自动处理的部分：只取「摘要」到「参考文献 / 致谢 / 附录 / 攻读学位期间成果 / 作者简介」之前的正文区间；按页删除校名页眉和每页重复的章名；PDF 回流时「2.2.2游戏…」「一、研究背景」这类无空格编号标题单独成段，不粘进正文；目录区在正文长段或目录条目再次出现（正文章标题）处结束，最多 150 段，老排版无点线目录不会吞掉全文；排除目录、声明正文、无空格编号（`[262]谢雨萍…`）与带 `[J][M]` 标识的参考文献；内容相同的副本只收一份（`doc_id` 按文件 MD5）。

## 6. 入库后检查

看输出旁边的 `*.stats.json`：

- `skipped_year` / `skipped_no_year`：被年份拦下的篇数，回头补清单
- `skipped_no_names`：拿不到姓名的篇数，补清单 `names` 后重跑
- `skipped_ocr_noisy`：OCR 噪声过重整篇跳过的篇数，换文字版或剔除
- `skipped_over_excluded`：排除段占比过高整篇跳过的篇数，人工打开确认是扫描件还是规则误判
- `suspect_early_end`：正文终点疑似判早的文件名，逐篇抽查
- `skipped_dup_file`：内容重复的副本数，不用处理
- `per_file[].names_source`：`manifest` / `auto` / `manifest+auto`，只有 `auto` 的篇抽查时重点看人名
- `per_file[].running_lines`：删掉的页眉页脚行数，长论文为 0 说明页眉没识别到，要抽查
- `per_file[].kept = 0`：基本是扫描件或解析失败，人工打开确认后从清单删除
- `per_file[].excluded`：`front_matter`、`back_matter`、`toc`、`reference`、`ocr_noise`、`non_chinese` 等排除原因；`back_matter` 占全篇一半以上说明正文终点判早了，要抽查
- `by_section`：训练集各章节都应有样本，只剩摘要 / 引言说明抽样没生效

- `excluded.unmatched`：在 PDF 文字层里找不到原文的段（切段拼错），按篇数不应超过个位数

### 6.1 进训练前校验（必经）

评测集和训练集**一起**传给校验脚本，才能查出跨集泄漏；不通过（退出码 1）不准进 `build_dataset`：

```bash
python -m ml.datasets.text.validate_dataset \
  ml/datasets/text/data/evalsets/eval_real_thesis.jsonl ml/datasets/text/raw/custom/thesis_human.jsonl \
  --report ml/datasets/text/data/validate-report.json \
  --stats ml/datasets/text/data/evalsets/eval_real_thesis.stats.json ml/datasets/text/raw/custom/thesis_human.stats.json \
  --review-html ml/datasets/text/data/review.html --pdf-root ml/datasets/text/raw/thesis --review-n 30
```

| 级别 | 规则 | 处理 |
|---|---|---|
| error（行级） | schema 不合法、长度越界、`meta` 必填缺失、年份 > 2022、残留声明 / 致谢 / 成果清单 / 参考文献 / 校名页眉 / 目录 / 手机邮箱身份证学号 | 默认零容忍；查 `examples` 定位原因，修规则或剔除该篇后重跑 |
| error（数据集级） | 同一篇（`doc_id`）、同一学校、同一段文本同时出现在训练和评测 | 回到 §3 重新按学校切分 |
| error（批次统计，`--stats`） | 见下表，任一项不达标 | 报告 `stats_gate.checks[].detail` 列出涉及的文件，逐篇处理后重跑入库 |
| warning | 段首 / 段尾不完整、疑似章节标题残留、OCR 噪声偏高、同集重复 | 不拦截，抽查时重点看 |

批次统计阈值（每个 stats 文件分别判定，参数可调，调宽要在批次记录里写原因）：

| 检查项 | 默认阈值 | 参数 |
|---|---|---|
| 质量原因跳过占比（缺年份、无姓名、OCR、排除率过高；年份晚于上限不算） | ≤ 0.2 | `--max-skip-ratio` |
| 未跳过却 0 段入集的篇数 | 0 | `--max-kept-zero` |
| 单篇在原文找不到的段数（`unmatched`） | ≤ 9 | `--max-unmatched-per-doc` |
| 正文终点疑似判早的篇数 | 0 | `--max-early-end` |
| 只靠封面自动抽名的篇数占比 | ≤ 0.2 | `--max-auto-names-ratio` |
| 章节种类（不含「正文」） | ≥ 4，且含方法 / 实验 / 结果 / 结论之一 | `--min-section-kinds` |

`meta` 必填字段统一定义在 `schema.py` 的 `REQUIRED_META`：论文数据为 `file / md5 / page_start / page_end / section / year`，`school` 有值时参与泄漏校验。报告和抽查页含原文片段，只留本地。

### 6.2 人工抽查

打开 `review.html`：每段左边是 PDF 原页截图（黄色高亮为段落首尾定位，需 `pymupdf`），右边是切出的段落。
逐条标「通过 / 不通过」并写原因，点「导出结果 JSON」存档。每批抽 30 段，有 1 段不通过就回到脚本修规则，不要手工删掉了事。

## 7. 存储与安全

- 原始论文和产出 JSONL 都**不进 git**（`ml/datasets/**/raw/`、`data/` 已在 .gitignore）。
- 数据版本走 DVC → MinIO，只给参与训练的人开权限。
- 清单与授权记录随数据一起归档；作者要求撤回时，按 `file` 从清单、原始目录、产出 JSONL 中一并删除，并重新切分。

## 8. 公开数据集使用规则

商用模型权重只能用可商用许可的数据训练，研究许可的只做评测：

| 数据集 | 许可 | 用途 | 入口 |
|---|---|---|---|
| HC3-Chinese | CC-BY-SA | 训练 | `build_dataset --sources hc3` |
| CSL | Apache 2.0 | 训练（人类锚点 + 生成种子） | `--sources csl` |
| M4（中文子集） | Apache 2.0 | 训练 + 溯源 | `--sources m4` |
| CHEAT | 研究用 | **只评不训**（默认），拿到商业授权后才能 `--cheat-into-train` | 邮件申请后放 `raw/cheat/` |
| MAGE | 研究用 | 暂不做：英文数据集，与中文检测不对口 | — |

`dataset-build-plan.md` 已按本节口径同步。

## 9. W1–2 检查清单

- [ ] 确定论文来源，授权书模板定稿并签回
- [ ] 发 CHEAT 授权申请（同时问商业授权）
- [ ] 清单模板发给提供方，按 §4 收齐九列
- [ ] 先拿 20~30 篇试跑，`validate_dataset` 通过且 §6.2 抽查 30 段全部通过后再批量
- [ ] eval / train 按学校切分落目录
- [ ] 产出 `eval_real_thesis.jsonl` + `thesis_human.jsonl`，DVC 打 tag
- [ ] 预拉 HC3 / CSL / M4：`python -m ml.datasets.text.download_datasets --only csl,hc3,m4`
