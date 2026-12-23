# NLP 课程实验：中文 AI 生成文本检测（DetectRL-ZH）

> 2026-12 · 分支 `course/nlp-detectrl` · 一键脚本 `training/scripts/course_nlp.sh` · 配置 `ml/configs/text/course/`
> 实验执行须遵守 [实验规范](实验规范.md)。
> 用途：《自然语言处理》课程项目（2026–2027 第一学期）。在产品文本检测链路上，用公开基准 DetectRL-ZH 做可复现的对照与消融实验。

## 1. 许可与边界

- DetectRL-ZH（NLPCC 2025 Task 1）为**研究用许可**，见 `docs/design/DATASETS.md`。
- 本目录全部配置产出的 checkpoint **只用于课程 / 研究**：版本号统一为 `course-` 前缀，**不登记 `VERSIONS.md`，不部署**。
- 原始数据和转换产物都在 gitignore 目录，不入库：
  - 原始数据：`ml/datasets/text/raw/nlpcc2025-task1/`
  - 转换产物：`ml/datasets/text/data/detectrl/`
  - checkpoint：`ml/checkpoints/text/course/`
- 课程代码对产品没有副作用：新增的 `use_cnn` / `use_surface` 开关默认打开，旧 checkpoint 可 strict 加载；`AUGMENTS` 只在末尾追加。

## 2. 数据

转换脚本：`ml/datasets/text/ingest_detectrl.py`。

| 划分 | 来源 | 规模 | 说明 |
|---|---|---|---|
| train | 官方 train | 32,400（AI 24,300 / 人类 8,100） | ASAP、CNewSum、CSL 三领域 × human / gpt4o / glm / qwen |
| val | 官方 dev | 2,800（AI 1,700 / 人类 1,100） | 只用于早停、校准、选阈值 |
| eval_normal | test id 1–4000 | 4,000 | 无攻击，**主结果** |
| eval_attack | test id 4001–7000 | 3,000 | AI 样本 augment 依次为 `mixcase` / `backtranslate` / `homoglyph`，各 1,000 条 |
| eval_len64 / 128 / 256 / 512 | test id 7001–11000 | 各 1,000 | 长度鲁棒性 |

- 测试集是 STORAL 创意写作，AI 文本由 DeepSeek-V3 生成。**领域和生成模型都与训练集不同**，本身就是跨域、跨模型泛化评测。
- 场景映射：asap → `self_media`，cnewsum → `other`，csl → `academic_master`。
- 训练时按 `train_total: 16200` 做 1:1 采样（人类 8,100 全取，AI 等量抽取），与测试集先验一致。
- 官方指标为 **Macro-F1**，同时报告 AUROC。排行榜参考：第一 0.9904，第二 0.9571，第三 0.9445。

## 3. 实验矩阵

所有实验共用以下设置，每组只改一个因素：

- backbone：`hfl/chinese-roberta-wwm-ext`
- batch 16 × 梯度累积 2，lr 2e-5，解冻顶层 8 层，bf16
- 轮数：yaml 写的是 3 epoch，受 6 GB 显存限制，**主矩阵统一为 1 epoch 并开梯度检查点**；3 epoch 只作为补充组（c1、c2-3ep、c3-3ep）。划分见实验规范 §3.1
- 环境必须装 jieba（文体特征依赖它，缺失时训练入口直接报错）
- 例外：f4 系列（方法③）的底座换成 Qwen2.5-7B + LoRA，训练设置见实验规范 §3.2、§5.4

| 编号 | 配置文件 | 内容 | 回答的问题 |
|---|---|---|---|
| c1 | `course-c1-cls-plain.yaml` | `cls_only`，CE，不加 R-Drop / EMA / FGM / 在线增强 | 标准微调基线 |
| c2 | `course-c2-cls.yaml` | c1 + Focal / R-Drop / EMA / FGM / 在线增强 | 训练技巧带来多少提升 |
| c3 | `course-c3-fusion.yaml` | CLS + 多尺度 CNN + 30 维文体特征融合 | **主模型** |
| c4 | `course-c4-no-cnn.yaml` | c3 去掉 CNN 支路 | CNN 支路的贡献 |
| c5 | `course-c5-no-surface.yaml` | c3 去掉文体特征支路 | 文体特征的贡献 |
| c6 | `course-c6-fusion-mtl.yaml` | c3 + 溯源头（权重 0.3）+ SupCon（权重 0.1） | 多任务是否有助于跨模型泛化 |
| f2 | `course-f2-fusion-crop.yaml` | c3 + 长度截断增强：训练时以 50% 概率把文本截成 32–600 字的前缀（对数均匀），文体特征按截断后的文本重算；val 不截断 | 训练时补上短文本分布，能否缓解 len64 / len128 的失效 |
| f3 | 无（后处理 `ml/experiments/course_nlp/lencal.py`） | 不训练：把 val 截成 32–768 字的 10 个长度档，每档抽成 1:1 后单独拟合温度 + Platt，推理时按字数选档，阈值 0.5 | 短文本失效是不是阈值问题；`eval` 时对每个模型自动执行 |
| f4a | 待实现 | 把 c3 的骨干换成 Qwen2.5-7B + LoRA（4bit 量化），语义表示取最后一层 | 换成大模型底座本身能带来多少提升 |
| f4b | 待实现 | 在 f4a 基础上改读中间层：训练前只用训练集做加噪验证选出层窗口，取窗口内各层的平均 | 中间层能否提高抗攻击能力 |
| f4c（可选） | 待实现 | 在 f4b 基础上去掉 CNN 和文体特征支路 | 融合头换到大模型上是否仍有增益 |
| f5 | 无（后处理，待实现） | 不训练：整篇做一次前向，按句末标点切句，用同一个分类头给每句打分后取最大值；在 val 上重新校准 | 混写文本能否靠逐句打分检出 |

> 产品自身的 v0.1 与 v0.2 之间同时改了 backbone、数据增强和架构，不能直接作为消融结论。上表就是为了把这些因素拆开。

## 4. 远程 GPU 运行

```bash
git fetch && git checkout course/nlp-detectrl
bash training/scripts/course_nlp.sh data     # clone NLPCC-2025-Task1 并转换数据
bash training/scripts/course_nlp.sh smoke    # 200 条 dry-run + 零样本各 16 条，验证环境、模型下载和显存
bash training/scripts/course_nlp.sh all      # data → c1–c6 → 传统基线 → c1/c3 补种子 → 零样本 → 汇总 → 打包
```

`all` 依次执行以下内容：

| 阶段 | 内容 | 次数 |
|---|---|---|
| c1–c6 | 按主矩阵口径（1 epoch + 梯度检查点）每组训练一次，按 0.5 阈值和 val Youden 阈值各评测一次；c1 的目录为 `c1-cls-plain-1ep` | 6 次训练 |
| baselines | b1 TF-IDF + LR、b2 TF-IDF + 线性 SVM、b3 文体特征 + LR，只用 CPU | 约 5 分钟 |
| seeds | c1-1ep、c3 用种子 43、44 重跑（实验规范 §4） | 4 次训练 |
| zeroshot | Qwen2.5-1.5B（observer）和 Qwen2.5-1.5B-Instruct（performer）对 val、6 套评测集、train 打分，再在 val 上定阈值，最后评测 | 约 4.6 万条文本 |
| aggregate | 汇总为 `results.md`，随包回传 | 秒级 |

也可以单独执行：

```bash
bash training/scripts/course_nlp.sh train c3-fusion        # 主矩阵口径，默认种子（42）
bash training/scripts/course_nlp.sh train c3-fusion 43     # 指定种子，产物目录为 c3-fusion-s43/
bash training/scripts/course_nlp.sh train c1-cls-plain 43  # c1 自动用 -1ep 后缀：c1-cls-plain-1ep-s43/
bash training/scripts/course_nlp.sh eval  c3-fusion 43
bash training/scripts/course_nlp.sh seeds
RUN_TAG=3ep EPOCHS=3 bash training/scripts/course_nlp.sh train c3-fusion   # 补充组：改轮数必须给目录后缀
FORCE=1 bash training/scripts/course_nlp.sh train c3-fusion 43             # 崩溃后同编号重跑（实验规范 §7）
bash training/scripts/course_nlp.sh zeroshot               # 可设 ZS_BATCH（默认 8）、ZS_OBSERVER、ZS_PERFORMER
bash training/scripts/course_nlp.sh baselines
bash training/scripts/course_nlp.sh aggregate
bash training/scripts/course_nlp.sh pack
```

### 耗时（粗估，未实测）

- A100 上单组训练约 20–40 分钟，10 次训练共 3.5–7 小时。
- 零样本打分约 0.5–1 小时。
- 显存不足时调小 `ZS_BATCH`。

### 产物

每组产出写在 `ml/checkpoints/text/course/<exp>[-<后缀>][-s<种子>]/`：

| 文件 | 内容 |
|---|---|
| `best.pth` | 权重，不回传 |
| `metrics.json` | val 指标与各类阈值 |
| `eval-report.json` | 6 套评测集指标（校准后 0.5 阈值，主结果），attack 集另有 `by_augment` 细分 |
| `eval-report.youden.json` | 同上，改用 val 上的 Youden 阈值 |
| `eval-report.lencal.json` | f3 长度分档校准后的结果，`buckets` 字段记录各档参数和样本量；另有 `run-meta.lencal.json` |
| `preds/<评测集>.jsonl` | 逐条预测：文本指纹（sha1 前 16 位，与零样本分数同口径）、标签、攻击类型、来源、字数、logit、校准概率、判定；不含原文，随 `pack` 回传，用于错例分析和画图 |

在加入逐条预测和 f3 之前跑完的组，没有 `preds/` 和 `eval-report.lencal.json`，只需重跑评测，不必重训。每组约 6–10 分钟，其中 f3 要对 val 的各长度档做推理。评测是确定性的，`eval-report.json` 会被重写成相同的内容：

```bash
bash training/scripts/course_nlp.sh eval c2-cls                       # c2–c6 同理
bash training/scripts/course_nlp.sh eval c1-cls-plain                 # 对应 c1-cls-plain-1ep
RUN_TAG= bash training/scripts/course_nlp.sh eval c1-cls-plain        # 3 epoch 的 c1-cls-plain
RUN_TAG=3ep bash training/scripts/course_nlp.sh eval c2-cls           # c2-cls-3ep，c3-fusion-3ep 同理
```
| `run-meta.json` | git commit、工作区是否有改动、GPU 型号与显存峰值、库版本（含 jieba）、种子、实际轮数、是否开梯度检查点、文体特征分词方式、训练时长 |
| `config.snapshot.yaml` | 实际生效的配置（含覆盖后的种子、轮数、梯度检查点） |

零样本方法的产出写在 `ml/checkpoints/text/course/zeroshot/`：

| 文件 | 内容 |
|---|---|
| `scores/<split>.jsonl` | 每条样本的 4 种原始分数和文本指纹（不含原文），供第二阶段使用 |
| `z1-loglik/` … `z4-binoculars/eval-report.json` | 各方法评测结果 |
| `run-meta.score.json` / `run-meta.eval.json` | 运行信息 |

日志写到 `ml/checkpoints/text/course/` 下，每组实验的日志落在自己的产物目录里（实验规范 §6）：

- `<exp>/<exp>.train.log`、`<exp>/<exp>.eval.log`、`<exp>/<exp>.eval-youden.log`
- `zeroshot.score.log`、`zeroshot.eval.log`、`baselines.log`
- `run-all.log`：总日志，逐条记录命令的开始 / 结束时间、耗时、退出码；命令失败时附错误摘要并中止，不会继续下一组

b 系列产出写在 `ml/checkpoints/text/course/b*/`，文件与 c 系列相同，只是没有权重；`metrics.json` 额外记录 C 网格搜索的结果。

`pack` 打包指标、配置快照、运行信息、日志、零样本分数和 `results.md`，**不含权重**。产物为 `course-results-<时间>.tar.gz`，回传它即可。

### 本地生成正式结果表

回传包解压后，在本地执行：

```bash
python -m ml.experiments.course_nlp.aggregate --root <解压目录> --out docs/reports/course-nlp/results.md
```

`results.md` 的内容：

- 全测试集 Macro-F1（6 套评测集的混淆矩阵相加，与官方榜单口径一致）
- 各评测集的 Macro-F1 和 AUROC
- Youden 阈值下的结果
- 攻击细分
- 按实验规范 §4 做的显著性判定
- 运行信息

## 5. 为课程实验修复的训练链路问题

以下问题在产品训练链路中原本就存在，已在本分支修复，产品训练也会受益。

| 提交 | 问题 | 影响 |
|---|---|---|
| `0da79d2` | FGM 在冻结 embedding 时扰动 0 个参数，静默失效 | 开了 FGM 实际等于没开 |
| `0da79d2` | `scenario_mix` 为空时采样返回空训练集 | 配置不写场景配比就训不起来 |
| `0da79d2` | numpy 2 移除 `np.trapz`，AUROC 计算报错 | 新环境评测直接崩溃 |
| `0da79d2` | 评测缺少 Macro-F1 | 无法与官方榜单对齐 |
| `03ee8dc` | 不开溯源头和 SupCon 时，forward 返回值解包失败，训练第一步就崩 | `v0.1.0-baseline` 这类配置无法训练 |
| `03ee8dc` | collate 是闭包，Windows / macOS 的 spawn 多进程无法 pickle | `num_workers>0` 时报错 |

**显存提醒**：FGM 修好后会解冻 word embedding。RoBERTa（2.1 万词表）只多几百 MB。产品用的 mDeBERTa 有 25 万词表，优化器状态加上 EMA 约多占 3 GB，小显存卡训练产品模型时需要留意。

## 5.1 课程演示

课程演示是一套独立的本机网页（`ml/experiments/course_nlp/demo/`），**和产品的推理服务、前端完全分开**：

- 不用 `deploy/inference-python` 和 `aigc-web`，不读写产品 `.env`，不登记 `VERSIONS.md`；
- 只监听 `127.0.0.1`，不提供修改监听地址的参数，局域网内其他机器访问不到；
- 只依赖 Python 标准库加训练侧的 checkpoint 加载代码，概率口径与 `eval.py` 完全一致；
- 示例文本在运行时从本地评测集随机抽取，不写进仓库。

在有 `best.pth` 的机器上运行：

```bash
python -m ml.experiments.course_nlp.demo.server \
  --model c1=ml/checkpoints/text/course/c1-cls-plain-1ep/best.pth \
  --model c3=ml/checkpoints/text/course/c3-fusion/best.pth
# 浏览器打开 http://127.0.0.1:7860
```

| 参数 | 说明 |
|---|---|
| `--model 名称=路径` | 可重复给多个，结果并排对比 |
| `--threshold-key` | 默认 `default_0_5`（主结果口径），可改 `youden` |
| `--seed` | 固定示例抽样，排练和正式演示抽到同一组示例 |
| `--online` | 默认只用本地缓存的分词器和骨干，避免现场卡在下载；首次运行若缓存缺失再加此参数 |

页面分四块：

1. **输入**：可以手动输入，也可以点示例按钮抽取，示例分为正常、三种攻击、64 字短文本；
2. **检测结果**：显示每个模型校准后的 AI 概率、阈值位置和判定，示例检测后会揭晓真实标签并标出对错；
3. **文体读数**：句长、连接词、TTR 等，说明融合模型的文体特征支路在看什么；
4. **本场记录**：每次检测记一行，改几个字再测时显示概率变化，同时统计各模型的命中数。

演示建议：
- 先演示正常样本；
- 再演示攻击样本，可以先让台下猜，再点检测；
- 最后如实演示 64 字短文本判错的情况；
- 用 CPU 推理即可，单条不到 1 秒；
- 提前录一份屏幕录像备用。

## 6. 本地验证

本地 CPU 用 `hf-internal-testing/tiny-random-BertModel` 做冒烟测试，以下各项都已通过：

- 6 组配置都完整跑通训练、保存、重载，并通过 `eval.py` CLI 评估了 6 套评测集。
- 每组的开关状态（CNN、文体特征、溯源头）符合预期。
- 删掉新字段的旧 checkpoint 能按 fusion 全开 strict 加载。
- Macro-F1、AUROC 与 sklearn 结果一致。
- 采样 32,400 条耗时 0.02 s，1:1 配比正确。

用的是随机初始化的 tiny 模型，指标没有意义，只证明链路能跑通。

## 7. 后续计划

1. **已完成**：
   - 多种子重复实验
   - Youden 阈值评测
   - 运行信息记录
   - 零样本基线 z1–z4
   - 传统基线 b1–b3
   - 结果汇总脚本
2. **本地预跑的发现**：TF-IDF 基线在跨域测试集上 AUROC 很高，normal 集约 0.98，但默认阈值下 AI 召回很低，64 字档仅约 2%，人类误判却接近 0。这说明问题出在阈值随领域和长度发生了偏移，而不是两类文本分不开。可以作为报告"问题与挑战"一节的素材。
3. **创新点：方法③**（2026-12-23 确认）。口径、依据和不采用的组件见实验规范 §3.2。
   - 方法组成：
     - f4a：底座换成 Qwen2.5-7B + LoRA，融合头沿用；
     - f4b：语义表示改用中间层，层由加噪验证选出；
     - f5：推理时加句级 MIL。
   - f1 降为可选：原计划把零样本分数作为第四路输入。但它和统计支路是同一类信号，而代理实验里统计支路一遇到攻击效果就反转。
   - 实现顺序：
     1. 选层脚本；
     2. f4 底座和配置，接入 `course_nlp.sh`；
     3. f5 后处理；
     4. 结果汇总。
   - 先用 f4a 跑一个种子，确认链路能跑通、测出耗时，再安排 3 个种子。
   - 开跑前先查清 DetectRL-ZH 的形近字攻击是普通汉字替换，还是 Unicode 兼容字符，再决定纠错还原要不要作为附加实验。
4. **分析与报告**：
   - 图表：主结果表、长度曲线、攻击细分、混淆矩阵、token 概率热力图、特征分布
   - 课程报告按模板写 3000–5000 字，放在本目录
