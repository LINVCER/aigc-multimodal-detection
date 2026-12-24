"""
结果汇总：从各实验的 eval-report / run-meta 生成 docs/reports/course-nlp/results.md（实验规范 §6：结果表不手抄）
================================================================================================

输入目录可以是远程的 ml/checkpoints/text/course，也可以是 course_nlp.sh pack 回传包解压后的目录。
自动发现：<root>/<run>/eval-report.json 与 <root>/zeroshot/<z编号>/eval-report.json；
run 目录名形如 c3-fusion 或 c3-fusion-s43（-s 后为种子）。

生成内容：
0. 分组口径：主矩阵（1 epoch）/ 3 epoch 补充组 / 缺 jieba 的口径对照 / f 系列 / b 系列 / z 系列
1. 每组内：全测试集 Macro-F1（官方口径，6 套评测集混淆矩阵相加）+ 各评测集 Macro-F1
2. 每组内：各评测集 AUROC（不依赖阈值）
3. 每组内：Youden 阈值下的 Macro-F1（c / f / b；z 系列主结果即 Youden）
4. f3-lencal 长度分档校准后的 Macro-F1（后处理，作用于各微调模型）
5. 每组内：攻击细分（三种攻击下 AI 的召回，以及人类样本的 FPR）
6. 主矩阵内：显著性判定（多种子实验相对对照组，默认 c1-cls-plain-1ep），按实验规范 §4 判"提升 / 持平 / 下降"；
   同节附方法③的关键对比（c3b / f4 系列）
7. f 系列内：f5-mil 句级多示例打分（后处理，只作用于 f4 系列）：Macro-F1、AUROC、Youden 阈值、攻击细分、各评测集人类 FPR
8. 运行信息：commit、GPU、显存峰值、耗时

用法::

    python -m ml.experiments.course_nlp.aggregate --root ml/checkpoints/text/course \\
        --out docs/reports/course-nlp/results.md
"""
from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import time
from collections import defaultdict

import numpy as np

SETS = ("normal", "attack", "len64", "len128", "len256", "len512")
ATTACKS = ("mixcase", "backtranslate", "homoglyph")
PREFIX_ORDER = {"c": 0, "f": 1, "b": 2, "z": 3}
# 显著性判定的对照组：主实验矩阵统一为 1 epoch（实验规范 §3.1），因此对照是 1 epoch 的 c1
DEFAULT_BASELINE = "c1-cls-plain-1ep"
DEFAULT_SEED = 42
MIN_DELTA = 0.005          # 实验规范 §4：Macro-F1 差值至少 0.005 才可能算提升
SEEDED_PREFIXES = ("c", "f")   # 有训练随机性、需要多种子的系列；b / z 是确定性的
# 实验规范 §3.1、§4：方法③的关键对比，每对为（实验组, 对照组）。
# c3b 对照 c3 看 EMA 滞后的影响；f4a 以对照 c3b 的结果为准，对照 c3 的只作参考；f4b 对照 f4a
F4_PAIRS = (("c3b-fusion-noema", "c3-fusion"), ("f4a-qwen-fusion", "c3b-fusion-noema"),
            ("f4a-qwen-fusion", "c3-fusion"), ("f4b-qwen-mid", "f4a-qwen-fusion"))
_RUN_RE = re.compile(r"^(?P<code>.+?)(?:-s(?P<seed>\d+))?$")

# 分组口径（实验规范 §3.1）：主矩阵内部才允许互相比较，3 epoch 组只回答"轮数增加会怎样"
GROUP_ORDER = ("main", "supplement", "nojieba", "fusion", "baseline", "zeroshot")
GROUP_TITLES = {
    "main": "主矩阵（1 epoch）",
    "supplement": "补充组（3 epoch，只回答训练轮数）",
    "nojieba": "口径对照（训练时缺 jieba 的历史产物）",
    "fusion": "第二阶段改进（f 系列）",
    "baseline": "传统基线（b 系列，CPU）",
    "zeroshot": "零样本（z 系列）",
}
GROUP_NOTES = {
    "main": "主矩阵为 c1-cls-plain-1ep / c2-cls / c3-fusion / c4-no-cnn / c5-no-surface / c6-fusion-mtl，"
            "同为 1 epoch、同开梯度检查点。全部消融结论与显著性判定只看本节内部；只有 c1 与 c3 有 42/43/44 三个种子，"
            "其余为单种子并标 †。c1 / c2（cls_only）与 c5（use_surface=false）不走文体支路，训练时缺 jieba 不影响结果；"
            "c3 / c4 / c6 与 f2 是装有 jieba 0.42.1 的重跑产物。",
    "supplement": "只回答\"训练轮数从 1 增到 3 会怎样\"，不得与主矩阵混比。这批产物全部来自 commit 013ec45，"
                  "其中 c3 / c4 / c6 训练时还缺 jieba，轮数与分词方式同时变化（c2 / c5 不走文体支路，不受分词影响），"
                  "因此只能整体对照，不能把差异归因到轮数。",
    "nojieba": "运行时未安装 jieba，文体特征静默退化为字级统计（维度不变、数值不同），只说明口径差异。",
    "fusion": "改进方法，训练口径与主矩阵相同（1 epoch），但不参与消融结论。",
    "baseline": "确定性方法，无训练随机性，只跑一次，不需要 †。",
    "zeroshot": "输出无界分数，主结果即 val 上的 Youden 阈值（实验规范 §2.3）。",
}
GROUP_PURPOSE = {
    "main": "消融结论与显著性判定的唯一比较范围",
    "supplement": "轮数补充对照，不与主矩阵混比",
    "nojieba": "口径差异说明，不计入主矩阵",
    "fusion": "改进方法对照",
    "baseline": "外部参照",
    "zeroshot": "外部参照",
}


# ---------------------------------------------------------------------------
# 读取
# ---------------------------------------------------------------------------

def _load(path: str) -> dict | None:
    """
    读 JSON，不存在时返回 None
    @param path 文件路径
    @return 字典或 None
    """
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def discover_runs(root: str) -> list[dict]:
    """
    发现所有含 eval-report.json 的实验目录
    @param root 产物根目录
    @return [{name, code, seed, main, youden, meta}]，main 为主结果报告
    """
    dirs = sorted(glob.glob(os.path.join(root, "*", "eval-report.json")) +
                  glob.glob(os.path.join(root, "zeroshot", "*", "eval-report.json")))
    runs = []
    for rep_path in dirs:
        d = os.path.dirname(rep_path)
        name = os.path.basename(d)
        m = _RUN_RE.match(name)
        code = m.group("code")
        if code[:1] not in PREFIX_ORDER:
            continue
        meta = _load(os.path.join(d, "run-meta.json")) or _load(os.path.join(os.path.dirname(d), "run-meta.score.json")) or {}
        if m.group("seed"):
            seed = int(m.group("seed"))
        elif code[:1] in SEEDED_PREFIXES:
            seed = int(meta.get("seed", DEFAULT_SEED))
        else:
            seed = None
        main = _load(rep_path)
        # z 系列的主结果本身就是 val Youden 阈值，没有单独的 youden 报告
        youden = _load(os.path.join(d, "eval-report.youden.json"))
        lencal = _load(os.path.join(d, "eval-report.lencal.json"))     # f3-lencal 后处理结果，可能没有
        mil = _load(os.path.join(d, "eval-report.mil.json"))           # f5-mil 后处理结果，只有 f4 系列有
        mil_youden = _load(os.path.join(d, "eval-report.mil-youden.json"))
        runs.append({"name": name, "code": code, "seed": seed, "main": main, "youden": youden, "lencal": lencal,
                     "mil": mil, "mil_youden": mil_youden, "meta": meta})
    return runs


def code_sort_key(code: str) -> tuple:
    """
    实验编号排序：c → f → b → z，同前缀按数字
    @param code 编号，如 c3-fusion
    @return 排序键
    """
    num = re.match(r"^[a-z](\d+)", code)
    return PREFIX_ORDER.get(code[:1], 9), int(num.group(1)) if num else 0, code


def group_of(run: dict) -> str:
    """
    实验所属分组：b / z 按前缀，缺 jieba 的产物单独成组，其余按 run-meta 记录的轮数分主矩阵与补充组
    @param run discover_runs 的单个元素
    @return GROUP_ORDER 中的分组键
    """
    code = run["code"]
    prefix = code[:1]
    if prefix == "b":
        return "baseline"
    if prefix == "z":
        return "zeroshot"
    if code.endswith("-nojieba"):
        return "nojieba"
    if prefix == "f":
        return "fusion"
    return "supplement" if int(run["meta"].get("epochs") or 1) > 1 else "main"


def group_runs(runs: list[dict]) -> dict[str, list[dict]]:
    """
    按分组口径切开运行列表
    @param runs 全部运行
    @return {分组键: [运行...]}，键顺序与 GROUP_ORDER 一致
    """
    out: dict[str, list[dict]] = {k: [] for k in GROUP_ORDER}
    for r in runs:
        out[group_of(r)].append(r)
    return out


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------

def macro_f1_from_counts(tp: int, fp: int, fn: int, tn: int) -> float:
    """
    由混淆矩阵计算 Macro-F1（AI 类 F1 与人类类 F1 的平均）
    @param tp AI 判 AI
    @param fp 人类判 AI
    @param fn AI 判人类
    @param tn 人类判人类
    @return Macro-F1
    """
    def f1(a: int, b: int, c: int) -> float:
        return 2 * a / (2 * a + b + c) if a else 0.0
    return (f1(tp, fp, fn) + f1(tn, fn, fp)) / 2


def overall_macro_f1(report: dict) -> float:
    """
    全测试集 Macro-F1（官方口径）：6 套评测集同一阈值，混淆矩阵直接相加
    @param report eval-report
    @return Macro-F1；缺评测集时 NaN
    """
    sets = report.get("sets", {})
    if not all(s in sets for s in SETS):
        return float("nan")
    tot = {k: sum(int(sets[s][k]) for s in SETS) for k in ("tp", "fp", "fn", "tn")}
    return macro_f1_from_counts(**tot)


def mean_std(values: list[float]) -> tuple[float, float, int]:
    """
    均值与样本标准差（ddof=1），忽略 NaN
    @param values 各种子的取值
    @return (均值, 标准差, 有效个数)；只有 1 个值时标准差为 NaN
    """
    v = np.asarray([x for x in values if x is not None and not math.isnan(x)], dtype=np.float64)
    if len(v) == 0:
        return float("nan"), float("nan"), 0
    return float(v.mean()), float(v.std(ddof=1)) if len(v) > 1 else float("nan"), len(v)


def fmt(values: list[float], seeded: bool) -> str:
    """
    格式化一格：多种子写 均值 ± 标准差；需要多种子却只有 1 个的加 †
    @param values 各种子的取值
    @param seeded 该系列是否需要多种子
    @return 表格单元格文本
    """
    m, s, n = mean_std(values)
    if n == 0:
        return "—"
    if n > 1:
        return f"{m:.4f} ± {s:.4f}"
    return f"{m:.4f}†" if seeded else f"{m:.4f}"


def collect(runs: list[dict], report_key: str, getter) -> dict[str, list[float]]:
    """
    按编号收集某个指标在各种子上的取值
    @param runs discover_runs 的结果
    @param report_key main / youden
    @param getter 从报告取值的函数，取不到返回 None
    @return {编号: [取值...]}
    """
    out: dict[str, list[float]] = defaultdict(list)
    for r in runs:
        rep = r[report_key]
        if rep is None:
            continue
        try:
            v = getter(rep)
        except (KeyError, TypeError):
            v = None
        if v is not None:
            out[r["code"]].append(float(v))
    return out


# ---------------------------------------------------------------------------
# 表格
# ---------------------------------------------------------------------------

def md_table(header: list[str], rows: list[list[str]]) -> str:
    """
    生成 markdown 表格
    @param header 表头
    @param rows 行
    @return 表格文本
    """
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines)


def metric_table(runs: list[dict], codes: list[str], report_key: str, metric: str, with_overall: bool) -> str:
    """
    各编号 × 各评测集的指标表
    @param runs 实验列表
    @param codes 有序编号
    @param report_key main / youden
    @param metric 指标名（macro_f1 / auroc）
    @param with_overall 是否加全测试集 Macro-F1 列
    @return 表格文本
    """
    seeds = {c: sorted({r["seed"] for r in runs if r["code"] == c and r[report_key] is not None and r["seed"] is not None})
             for c in codes}
    header = ["编号", "种子"] + (["全测试集"] if with_overall else []) + list(SETS)
    cols = []
    if with_overall:
        cols.append(collect(runs, report_key, overall_macro_f1))
    for s in SETS:
        cols.append(collect(runs, report_key, lambda rep, s=s: rep["sets"][s][metric]))
    rows = []
    for c in codes:
        if not any(c in col for col in cols):
            continue
        seeded = c[:1] in SEEDED_PREFIXES
        rows.append([c, ",".join(map(str, seeds[c])) or "—"] + [fmt(col.get(c, []), seeded) for col in cols])
    return md_table(header, rows) if rows else "（暂无结果）"


def attack_table(runs: list[dict], codes: list[str], report_key: str = "main") -> str:
    """
    攻击细分：attack 集上三种攻击的 AI 召回，以及人类样本 FPR
    @param runs 实验列表
    @param codes 有序编号
    @param report_key main（主结果阈值）/ mil（f5-mil）等
    @return 表格文本
    """
    cols = [collect(runs, report_key, lambda rep, a=a: rep["sets"]["attack"]["by_augment"][a]["recall"]) for a in ATTACKS]
    cols.append(collect(runs, report_key, lambda rep: rep["sets"]["attack"]["by_augment"]["none"]["fpr"]))
    cols.append(collect(runs, report_key, lambda rep: rep["sets"]["normal"]["recall"]))
    rows = [[c] + [fmt(col.get(c, []), c[:1] in SEEDED_PREFIXES) for col in cols]
            for c in codes if any(c in col for col in cols)]
    return md_table(["编号"] + [f"{a} 召回" for a in ATTACKS] + ["人类 FPR", "对照：normal 召回"], rows) \
        if rows else "（暂无结果）"


def fpr_table(runs: list[dict], codes: list[str], report_key: str) -> str:
    """
    各评测集的人类类 FPR（人写文本被判为 AI 的比例）；f5-mil 取各句最大值，句子越多越容易误报，需按长度档对照
    @param runs 实验列表
    @param codes 有序编号
    @param report_key main / mil 等
    @return 表格文本
    """
    cols = [collect(runs, report_key, lambda rep, s=s: rep["sets"][s]["fpr"]) for s in SETS]
    rows = [[c] + [fmt(col.get(c, []), c[:1] in SEEDED_PREFIXES) for col in cols]
            for c in codes if any(c in col for col in cols)]
    return md_table(["编号"] + list(SETS), rows) if rows else "（暂无结果）"


def significance_table(runs: list[dict], codes: list[str], baseline: str = DEFAULT_BASELINE) -> str:
    """
    实验规范 §4：多种子实验相对对照组的判定。差值绝对值大于两组标准差的较大者且不小于 0.005 才算提升 / 下降
    @param runs 实验列表
    @param codes 有序编号
    @param baseline 对照组编号
    @return 表格文本
    """
    metrics = {"全测试集": collect(runs, "main", overall_macro_f1),
               "normal": collect(runs, "main", lambda rep: rep["sets"]["normal"]["macro_f1"]),
               "attack": collect(runs, "main", lambda rep: rep["sets"]["attack"]["macro_f1"])}
    base = {k: mean_std(v.get(baseline, [])) for k, v in metrics.items()}
    if base["全测试集"][2] < 2:
        return f"（{baseline} 不足 2 个种子，暂不判定）"
    rows = []
    for c in codes:
        if c == baseline or c[:1] not in SEEDED_PREFIXES:
            continue
        row = [c]
        for k, col in metrics.items():
            m, s, n = mean_std(col.get(c, []))
            bm, bs, _ = base[k]
            if n < 2:
                row.append("单种子，不判定")
                continue
            delta, bar = m - bm, max(s, bs)
            verdict = "持平"
            if abs(delta) > bar and abs(delta) >= MIN_DELTA:
                verdict = "提升" if delta > 0 else "下降"
            row.append(f"{delta:+.4f}（阈 {bar:.4f}）{verdict}")
        rows.append(row)
    return md_table(["编号（对比 " + baseline + "）"] + list(metrics), rows) if rows else "（暂无多种子实验）"


def f4_pairs_section(runs: list[dict], codes: list[str]) -> str:
    """
    方法③的关键对比（F4_PAIRS），判定规则同 significance_table
    @param runs 实验列表
    @param codes 有序编号
    @return 各对比的表格文本，没有 f4 结果时给出说明
    """
    parts = []
    for c, b in F4_PAIRS:
        if c not in codes:
            continue
        # 对照组还没跑时写明原因，不要误报成"暂无 f4 结果"
        parts.append(significance_table(runs, [c], b) if b in codes else f"（{c} 的对照组 {b} 暂无结果，暂不判定）")
    return "\n\n".join(parts) if parts else "（暂无 f4 结果）"


def runinfo_table(runs: list[dict]) -> str:
    """
    运行信息表
    @param runs 实验列表
    @return 表格文本
    """
    rows = []
    for r in sorted(runs, key=lambda r: (code_sort_key(r["code"]), r["seed"] or 0)):
        mt = r["meta"]
        sec = mt.get("train_time_sec") or mt.get("score_time_sec")
        rows.append([
            r["name"], str(r["seed"] if r["seed"] is not None else "—"),
            (mt.get("git_commit") or "—")[:7] + (" ⚠️有未提交改动" if mt.get("git_dirty") else ""),
            mt.get("gpu") or "CPU", f"{mt['gpu_peak_mem_gb']} GB" if mt.get("gpu_peak_mem_gb") is not None else "—",
            f"{sec / 60:.1f} min" if sec else "—",
        ])
    return md_table(["运行", "种子", "commit", "GPU", "显存峰值", "耗时"], rows) if rows else "（暂无）"


def render(root: str, baseline: str = DEFAULT_BASELINE) -> str:
    """
    生成完整 results.md 文本：先按口径分组，再在每组内出各节表
    @param root 产物根目录
    @param baseline 显著性判定的对照组编号
    @return markdown 文本
    """
    runs = discover_runs(root)
    if not runs:
        raise SystemExit(f"{root} 下没有找到任何 eval-report.json")
    codes = sorted({r["code"] for r in runs}, key=code_sort_key)
    grouped = group_runs(runs)
    mil_codes = [c for c in codes if any(r["code"] == c and r["mil"] is not None for r in runs)]
    dirty = [r["name"] for r in runs if r["meta"].get("git_dirty")]
    parts = [
        "# 课程实验结果汇总（DetectRL-ZH）",
        "",
        f"> 由 `ml/experiments/course_nlp/aggregate.py` 自动生成，**请勿手改**。生成时间 {time.strftime('%Y-%m-%d %H:%M')}，"
        f"共 {len(runs)} 次运行、{len(codes)} 个编号。",
        "> 口径：主矩阵是 1 epoch 的 c1-cls-plain-1ep、c2-cls、c3-fusion、c4-no-cnn、c5-no-surface、c6-fusion-mtl；"
        "3 epoch 组只作轮数补充对照，不得混比（实验规范 §3.1）。",
        "> 记法：多种子写\"均值 ± 标准差\"；† 表示需要多种子但只跑了 1 个，不能据此下\"优于\"结论（实验规范 §4）。"
        "目前只有 c1 与 c3 有种子 42/43/44，其余单种子。",
        "> 阈值：c / f 系列为校准后 0.5，b 系列为默认决策边界（LR 0.5 / SVM 0），z 系列为 val 上的 Youden 阈值（实验规范 §2.3）。",
        "> 官方排行榜（全测试集 Macro-F1）：第一 0.9904，第二 0.9571，第三 0.9445。",
    ]
    if dirty:
        parts.append(f"> ⚠️ 以下运行有未提交改动，需在备注中写明，否则不计入报告：{', '.join(dirty)}")
    parts += ["", "## 0. 分组口径", "",
              "| 分组 | 包含运行 | 用途 |", "|---|---|---|"]
    for key in GROUP_ORDER:
        if not grouped[key]:
            continue
        members = ", ".join(sorted({r["code"] for r in grouped[key]}, key=code_sort_key))
        parts.append(f"| {GROUP_TITLES[key]} | {members} | {GROUP_PURPOSE[key]} |")
    sec = 1
    for key in GROUP_ORDER:
        grp = grouped[key]
        if not grp:
            continue
        gcodes = sorted({r["code"] for r in grp}, key=code_sort_key)
        parts += [
            "", f"## {sec}. {GROUP_TITLES[key]}", "", GROUP_NOTES[key], "",
            f"### {sec}.1 Macro-F1", "",
            "\"全测试集\"为 6 套评测集混淆矩阵相加后的 Macro-F1，与官方榜单口径一致。", "",
            metric_table(grp, gcodes, "main", "macro_f1", with_overall=True),
            "", f"### {sec}.2 AUROC（不依赖阈值）", "",
            "AUROC 无法由混淆矩阵相加，因此没有\"全测试集\"列。", "",
            metric_table(grp, gcodes, "main", "auroc", with_overall=False),
        ]
        if key != "zeroshot":
            parts += [
                "", f"### {sec}.3 Youden 阈值下的 Macro-F1（补充）", "",
                "阈值在 val 上取 Youden 点，用于对照 val（AI 约 61%）与测试集（1:1）的先验差异。", "",
                metric_table(grp, gcodes, "youden", "macro_f1", with_overall=True),
            ]
        parts += ["", f"### {sec}.4 攻击细分（attack 集，主结果阈值）", "", attack_table(grp, gcodes)]
        if key == "main":
            parts += ["", f"### {sec}.5 显著性判定（相对 {baseline}，实验规范 §4）", "",
                      significance_table(grp, gcodes, baseline), "",
                      "方法③的关键对比（c3b 对照 c3 看 EMA 滞后的影响；f4a 以对照 c3b 的结果为准，"
                      "对照 c3 的只作参考；f4b 对照 f4a）：", "",
                      f4_pairs_section(runs, codes)]
        elif key == "fusion":
            parts += [
                "", f"### {sec}.5 句级多示例打分（f5-mil，后处理，只作用于 f4 系列）", "",
                "不重新训练：整篇一次前向，按 。！？； 切句，用同一个分类头给每句打分，整篇取各句 logit 的最大值；"
                "在 val 的 MIL 分数上重新拟合温度 + Platt，阈值 0.5。只用 val，不碰测试集；与本组主结果同一编号逐行对比即为增益。", "",
                f"#### {sec}.5.1 Macro-F1", "",
                metric_table(grp, mil_codes, "mil", "macro_f1", with_overall=True),
                "", f"#### {sec}.5.2 AUROC", "",
                metric_table(grp, mil_codes, "mil", "auroc", with_overall=False),
                "", f"#### {sec}.5.3 val Youden 阈值下的 Macro-F1（补充）", "",
                metric_table(grp, mil_codes, "mil_youden", "macro_f1", with_overall=True),
                "", f"#### {sec}.5.4 攻击细分（重点看 mixcase 召回）", "",
                attack_table(grp, mil_codes, "mil"),
                "", f"#### {sec}.5.5 各评测集的人类 FPR：主结果 → MIL", "",
                "取最大值会让句子多的人写文本更容易误报，按长度档对照两张表。", "",
                "主结果：", "",
                fpr_table(grp, mil_codes, "main"),
                "", "MIL：", "",
                fpr_table(grp, mil_codes, "mil"),
            ]
        sec += 1
    seeded = [r for r in runs if r["code"][:1] in SEEDED_PREFIXES]
    parts += [
        "", f"## {sec}. 长度分档校准后的 Macro-F1（f3-lencal，后处理）", "",
        "不重新训练：在 val 的截断副本上按长度分档拟合温度 + Platt（每档 1:1），推理时按字数选档，阈值 0.5。"
        "只用 val，不碰测试集；与各组主结果逐行对比即为该方法的增益。", "",
        metric_table(seeded, sorted({r["code"] for r in seeded}, key=code_sort_key), "lencal", "macro_f1",
                     with_overall=True),
        "", f"## {sec + 1}. 运行信息", "",
        runinfo_table(runs), "",
    ]
    return "\n".join(parts)


def main() -> None:
    """命令行入口"""
    p = argparse.ArgumentParser(description="汇总课程实验结果为 results.md")
    p.add_argument("--root", default="ml/checkpoints/text/course", help="产物根目录或 pack 解压目录")
    p.add_argument("--out", default="docs/reports/course-nlp/results.md")
    p.add_argument("--baseline", default=DEFAULT_BASELINE, help="显著性判定的对照组编号")
    args = p.parse_args()
    text = render(args.root, args.baseline)
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    print(f"已写入 {args.out}")


if __name__ == "__main__":
    main()
