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
| `--reject-ocr-layer` | 关 | 扫描件 OCR 文字层（逐字定位，超过 60% 的汉字片段是单字）整篇不收，只要原生电子版 |
| `--min-quality` | 0 | 质量分低于该值整篇跳过 |
| `--top-docs` | 0（不限） | 只保留质量分最高的 N 篇，其余记 `quality_rank` |

评测集不限段数，整篇入库，便于按篇统计误报率。

**多收、按篇严筛**：全量入库时不要追求每篇都解析干净，按目标篇数的 1.5~2 倍收论文，用 `--reject-ocr-layer` 去掉扫描件，再用 `--top-docs` 留质量分最高的。质量分 = 最终入集段数 / 正文区间段数，版式解析出问题的篇会被排除大量段落，分数自然偏低。被筛掉的篇看 `per_file[].skip` 和 `quality`，不用逐篇修规则。

PDF 必须用 pymupdf 解析（不再回退 pypdf：知网 PDF 经 pypdf 抽出来几乎一字一行）。脚本按文字坐标重建物理行（同一基线的片段拼成一行、识别首行缩进），兼容知网 OCR 文字层一字一片段、行带倾斜的情况。

脚本自动处理的部分：只取「摘要」到「参考文献 / 致谢 / 附录 / 攻读学位期间成果 / 作者简介」之前的正文区间；按页删除校名页眉和每页重复的章名，以及页底文献脚注（①… / 「1 董秀芳.…」，剥掉后跨页段落能接上）；PDF 回流时「2.2.2游戏…」「一、研究背景」「（一）研究现状」这类无空格编号标题，以及「参考文献」「在学期间研究成果」等后置标题、`[n]` 条目行单独成段，不粘进正文；带逗号句号的「第三章为……。」按正文处理；表格数据行单独排除（`table`），不改章节；目录区在正文长段或目录条目再次出现（正文章标题）处结束，最多 150 段，老排版无点线目录不会吞掉全文；排除目录、声明正文、无空格编号（`[262]谢雨萍…`）与带 `[J][M]` 标识的参考文献；段落补齐句子边界：段尾截到最后一个句末标点，续接上一段的开头半句去掉，全段没有句末标点的不收（`incomplete`）；去掉正文引用标号 `[4]`、圈号注号、着重号被抽成的句点；封面姓名兼容「作 者 曾晓冬」「论文作者 胡楠」「姓 名 袁 仑」等无冒号写法；内容相同的副本只收一份（`doc_id` 按文件 MD5）；中文字符 / 中文标点两侧的空格删掉（「2006 年」「D 公司」「， 对」），英文词之间保留；「数据来源：…」「注：…」等图表注释行按题注排除，不粘进下一段正文；OCR 把编号里的点识别成下划线（「3＿2.1」）、半括号编号（「3）」）、小写字母列表号（「b客户筛查」）都按标题切开；认不出关键词的章标题按章号记「第N章」，不再全部落进「正文」，裸编号（「7 …」「四、…」）只有紧接上一章才认，表格行「90 天 提起诉讼」和章内条目「7、…」不会被当成新章。

**空格规则人机两侧同口径**：删中文两侧空格用的是 `schema.normalize_spaces`，生成与改写清洗（`generate_thesis_domain.clean_generated`、`paraphrase_augment` 的混写单句）调用同一份。只清一侧，空格就会变成人机捷径：含英文字母的段落里，论文 PDF 抽取后 66.5% 带中英文间空格，HC3 的 ChatGPT 回答为 25.0%、人写为 15.9%。段长按删空格后的字数算，正好卡在 `MIN_CHARS` 边上的段可能因此少收。2026-12 之前生成的 L2 / L3 样本按旧规则清洗过，重建数据集前先对其 `text` 过一遍 `normalize_spaces`（或重跑清洗）。

## 6. 入库后检查

看输出旁边的 `*.stats.json`：

- `skipped_year` / `skipped_no_year`：被年份拦下的篇数，回头补清单
- `skipped_no_names`：拿不到姓名的篇数，补清单 `names` 后重跑
- `skipped_ocr_noisy`：OCR 噪声过重整篇跳过的篇数，换文字版或剔除
- `skipped_over_excluded`：排除段占比过高整篇跳过的篇数，人工打开确认是扫描件还是规则误判
- `suspect_early_end`：正文终点疑似判早的文件名，逐篇抽查
- `skipped_dup_file`：内容重复的副本数，不用处理
- `skipped_ocr_layer` / `skipped_low_quality` / `skipped_quality_rank`：被 `--reject-ocr-layer` / `--min-quality` / `--top-docs` 筛掉的篇数
- `text_layer`：`digital`（原生电子版）/ `ocr`（扫描件 OCR 层）篇数；`quality_median`：入集篇质量分中位数
- `per_file[].quality`：单篇质量分；`per_file[].text_layer`：单篇文字层类型
- `per_file[].names_source`：`manifest` / `auto` / `manifest+auto`，只有 `auto` 的篇抽查时重点看人名
- `per_file[].running_lines`：删掉的页眉页脚行数，长论文为 0 说明页眉没识别到，要抽查；对照 `per_file[].edge_top`（各页首尾最常见的行及页数）判断是本来没有页眉还是没识别出来
- `per_file[].footnote_lines`：删掉的页下脚注行数，文科论文为 0 时抽查脚注是否混进正文
- `per_file[].kept = 0`：基本是扫描件或解析失败，人工打开确认后从清单删除
- `per_file[].excluded`：`front_matter`、`back_matter`、`toc`、`reference`、`table`、`incomplete`、`ocr_noise`、`non_chinese` 等排除原因；`back_matter` 占全篇一半以上说明正文终点判早了，要抽查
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
| error（行级） | 评测集段带大模型删改记录（`llm_edit_in_eval`，见 §6.4） | 评测集从入库产出重新生成，不经过 `llm_trim` |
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

抽样默认 `--review-strategy risk`：按学校轮流抽（没填学校按文件），保证每个学校的版式都被看到；同校内优先抽切段高风险的段，卡片上会标出风险标签：

| `meta.risk` | 含义 |
|---|---|
| `after_excluded` | 紧挨在被排除段（表格、脚注、标题等）后面，最容易粘进残渣 |
| `cont` | 跨页 / 跨段续接拼出来的段 |
| `trimmed` | 段首或段尾截掉过半句 |
| `doc_first` / `doc_last` | 全篇第一段 / 最后一段，正文起止判错时先坏在这里 |

触发 warning 的段也优先抽。要做无偏的合格率估计时改用 `--review-strategy random`。

**评测集与训练集标准不同**：评测集决定「真论文误报率」这个对外指标，必须逐段人工核对（全部过一遍 `review.html`，`--review-n` 设为评测集段数），不准经过大模型处理；训练集段数大，靠自动关口 + 抽查 + 下面的回归集和大模型清洗兜底。

### 6.3 回归集

每次改 `ingest_thesis` 的规则前后都跑回归集，防止修好一个学校的版式、弄坏另一个学校的版式：

```bash
# 冻结：一批论文人工抽查确认无误后执行；期望文件含原文片段，放 raw/ 下不进 git
python -m ml.datasets.text.thesis_regression freeze --in ml/datasets/text/raw/thesis_regression \
  --manifest ml/datasets/text/raw/thesis_regression/manifest.csv \
  --expect ml/datasets/text/raw/thesis_regression/expect.json

# 检查：改完规则后跑，不通过退出码 1
python -m ml.datasets.text.thesis_regression check --in ... --manifest ... --expect ...
```

检查四项：整篇跳过原因不变；入集段数变化在 ±20% + 3 段内；冻结时每篇挑的 3 个锚点原文仍完整产出；产出没有 §6.1 的残留 error。每次试点出过问题的论文都加进回归集。改规则后结果变好（多救回一篇）也会报差异，人工确认后重新 `freeze`。2026-12 改空格规整时，用 20 篇试点论文按旧代码冻结、新代码检查：跳过原因和段数都没变，13 处差异里 12 处是锚点带中文两侧空格，1 处是删空格后段长 119 字、低于 `MIN_CHARS`（120）被少收，都属预期；正式回归集确认后重新 `freeze`。

### 6.4 大模型清洗（只删不改，仅训练集）

规则漏掉的少量残渣（粘进正文的页眉、表格行、脚注、半句）可交给大模型标出、由程序删除：

```bash
PARAPHRASE_BASE_URL=... PARAPHRASE_API_KEY=... PARAPHRASE_MODEL=... \
python -m ml.datasets.text.llm_trim --in ml/datasets/text/raw/custom/thesis_human.jsonl \
  --out ml/datasets/text/raw/custom/thesis_human.trim.jsonl --resume --workers 8
```

- 大模型只返回「要删的原文片段」或「整段丢弃」，不改写任何字。label 0 是作者原文，改写后就成了润色文本，标签会错。
- 程序逐条在原文中定位删除（片段必须恰好出现一次），再核对：结果是原文的子序列、删除不超过 40%（`--max-delete-ratio`）、不短于下限、以句末标点结尾。任一条不满足就不采纳，记入 `*.trim.rejects.jsonl`；整段丢弃的也进这个文件，抽查时一起看。
- 处理过的段都带 `meta.llm_trim`（模型、结论、删掉的片段），可追溯。接口报错或回复不合格的段原样保留，记 `verdict: invalid`。
- 评测集（`split` 不是 train / val）原样透传，不发给模型；§6.1 校验会拦下带删改记录的评测段。
- **运行前须确认**：论文原文发往外部 API 是否在授权范围内（§1），以及用哪家模型。
- 清洗后的文件同样要过 §6.1 校验和 §6.2 抽查。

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
- [ ] 试跑论文冻结为回归集（§6.3），之后改规则先过回归集
- [ ] eval / train 按学校切分落目录
- [ ] 产出 `eval_real_thesis.jsonl` + `thesis_human.jsonl`，DVC 打 tag
- [ ] 预拉 HC3 / CSL / M4：`python -m ml.datasets.text.download_datasets --only csl,hc3,m4`
