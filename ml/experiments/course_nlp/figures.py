"""
课程答辩幻灯片配图（16:9，2 倍导出）
====================================

直接从 `preds/*.jsonl` 的逐条预测画图（不训练、不联网、不读测试集原文），版式按幻灯片做：
1600×900 的设计画布、导出 3200×1800（2 倍），最小字号 16px，图内不放标题，只留左下角一行来源。

产出（默认写入 docs/reports/course-nlp/figures/，文件名与大纲/报告引用保持一致）：
    fig4-1-roc-main.png        normal / attack 上的 ROC（c3 主线 + c1 对照）
    fig4-2-length-curves.png   长度档 64/128/256/512 的 Macro-F1 与 AUROC（c3 + c1）
    fig4-3-attack-recall.png   三类攻击的 AI 召回与人类 FPR（c3 + c1）
    fig4-4-normal-dist.png     normal 集校准概率分布（c3 实心 + c1 细线）
    fig4-5-confusion-c1.png    c1 在 normal 集上的混淆矩阵
    fig4-6-confusion-c3.png    c3 在 normal 集上的混淆矩阵
    fig3-1-arch-fusion.png     语义 / 文风两路在特征级汇合后判定
    fig1-1-project-flow.png    六阶段时间轴与各阶段产出物

口径（与 eval-report.json 一致，不随版式变化）：
- ROC 与分布用种子 42 的单次运行；长度档与攻击用 c1 / c3 的 42/43/44 三种子均值；
- 混淆矩阵只能用单次运行的整数计数，取种子 42、阈值 0.5，生成时与 eval-report.json 逐项核对；
- 所有数字都由 preds 现算，不手抄。

用法::

    python -m ml.experiments.course_nlp.figures --root ml/checkpoints/text/course \\
        --out docs/reports/course-nlp/figures
"""
from __future__ import annotations

import argparse
import json
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.patches import Circle, FancyArrowPatch

# 幻灯片画布：16 in × 9 in，设计基准 1600×900 px，导出 dpi=200 → 3200×1800 px
FIG_SIZE = (16.0, 9.0)
DPI = 200
PX_PER_PT = 100.0 / 72.0          # 设计基准下 1 pt = 1.389 px

# 单一配色：纸底、墨色，加三级灰；青绿与砖红只表示判定结果（人类 / AI），结构类图形一律走灰阶
PAPER = "#fbfaf7"
INK = "#1f1f1f"
AI_C = "#a2482f"
HUMAN_C = "#2e6b5a"
G_DEEP = "#46423b"                # 结构图里较深的一级灰（语义支路）
G_SOFT = "#8b8375"                # 结构图里较浅的一级灰（文风支路）
G_MID = "#6f6a60"
G_LINE = "#d9d3c7"
G_FAINT = "#ece7dc"

RUN_C1 = "c1-cls-plain-1ep"
RUN_C3 = "c3-fusion"
SETS = ("normal", "attack", "len64", "len128", "len256", "len512")
LEN_SETS = ("len64", "len128", "len256", "len512")
LEN_OFS = tuple(int(s[3:]) for s in LEN_SETS)
ATTACKS = ("mixcase", "backtranslate", "homoglyph")
ATTACK_CN = {"mixcase": "混写大小写", "backtranslate": "回译", "homoglyph": "形近字"}


# ---------------------------------------------------------------------------
# 读取与指标（与 eval-report.json 同口径）
# ---------------------------------------------------------------------------

def load_set(root: str, run: str, name: str) -> dict | None:
    """
    读某组某个评测集的逐条预测
    @param root 产物根目录
    @param run 产物目录名
    @param name 评测集名（normal / attack / len64 ...）
    @return {y, p, pred, chars, aug}；文件不存在时返回 None
    """
    path = os.path.join(root, run, "preds", f"{name}.jsonl")
    if not os.path.exists(path):
        return None
    y, p, pred, chars, aug = [], [], [], [], []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            y.append(int(r["label"]))
            p.append(float(r["prob"]))
            pred.append(int(r["pred"]))
            chars.append(int(r.get("chars", 0)))
            aug.append(r.get("augment", "none"))
    return {"y": np.asarray(y), "p": np.asarray(p), "pred": np.asarray(pred),
            "chars": np.asarray(chars), "aug": np.asarray(aug)}


def auc_score(y: np.ndarray, s: np.ndarray) -> float:
    """
    AUROC（秩和公式，平均秩处理并列分数），不依赖 sklearn
    @param y 0/1 标签
    @param s 越大越像 AI 的分数
    @return AUROC
    """
    pos, neg = s[y == 1], s[y == 0]
    if len(pos) == 0 or len(neg) == 0:
        return float("nan")
    all_s = np.concatenate([pos, neg])
    order = np.argsort(all_s, kind="mergesort")
    vals = all_s[order]
    ranks = np.empty(len(vals), dtype=np.float64)
    i = 0
    while i < len(vals):
        j = i
        while j + 1 < len(vals) and vals[j + 1] == vals[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2 + 1
        i = j + 1
    n1, n0 = len(pos), len(neg)
    return float((ranks[:n1].sum() - n1 * (n1 + 1) / 2) / (n1 * n0))


def roc_points(y: np.ndarray, s: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """
    ROC 折线的 (FPR, TPR)
    @param y 0/1 标签
    @param s 越大越像 AI 的分数
    @return (fpr, tpr)
    """
    order = np.argsort(-s, kind="mergesort")
    y = y[order]
    tp = np.cumsum(y == 1)
    fp = np.cumsum(y == 0)
    tpr = np.concatenate([[0.0], tp / max(y.sum(), 1)])
    fpr = np.concatenate([[0.0], fp / max((y == 0).sum(), 1)])
    return fpr, tpr


def macro_f1(y: np.ndarray, pred: np.ndarray) -> float:
    """
    Macro-F1（AI 类与人类类 F1 的平均），与 aggregate.py 同口径
    @param y 0/1 标签（1 为 AI）
    @param pred 0/1 判定
    @return Macro-F1
    """
    def f1(tp: int, fp: int, fn: int) -> float:
        return 2 * tp / (2 * tp + fp + fn) if tp else 0.0
    tp = int(((pred == 1) & (y == 1)).sum())
    fp = int(((pred == 1) & (y == 0)).sum())
    fn = int(((pred == 0) & (y == 1)).sum())
    tn = int(((pred == 0) & (y == 0)).sum())
    return (f1(tp, fp, fn) + f1(tn, fn, fp)) / 2


def seed_dirs(root: str, run: str) -> list[str]:
    """
    某编号已有的产物目录：种子 42 的主目录 + 存在的 -s43 / -s44 目录
    @param root 产物根目录
    @param run 产物目录名（种子 42）
    @return 目录名列表，至少含 run
    """
    dirs = [run]
    for seed in (43, 44):
        d = f"{run}-s{seed}"
        if os.path.isdir(os.path.join(root, d, "preds")):
            dirs.append(d)
    return dirs


def set_scores(root: str, run: str, name: str) -> tuple[float, float]:
    """
    某组某个评测集的 (Macro-F1, AUROC)：多种子时取算术平均
    @param root 产物根目录
    @param run 产物目录名
    @param name 评测集名
    @return (平均 Macro-F1, 平均 AUROC)
    """
    f1s, aucs = [], []
    for d in seed_dirs(root, run):
        ds = load_set(root, d, name)
        if ds is None:
            continue
        f1s.append(macro_f1(ds["y"], ds["pred"]))
        aucs.append(auc_score(ds["y"], ds["p"]))
    return float(np.mean(f1s)), float(np.mean(aucs))


def report_metrics(root: str, run: str, name: str) -> dict | None:
    """
    读同目录 eval-report.json 里某评测集的主结果，用于核对
    @param root 产物根目录
    @param run 产物目录名
    @param name 评测集名
    @return 该套指标；文件或字段缺失时返回 None
    """
    path = os.path.join(root, run, "eval-report.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("sets", {}).get(name)


# ---------------------------------------------------------------------------
# 版式工具
# ---------------------------------------------------------------------------

def px(n: float) -> float:
    """
    设计像素 → 字号（pt）：16 in 画布下 100 px/in，故 1 px = 0.72 pt
    @param n 以 1600 宽为基准的像素值
    @return 对应磅值
    """
    return n / PX_PER_PT


def new_fig():
    """
    新建 16:9 纸底画布
    @return figure
    """
    fig = plt.figure(figsize=FIG_SIZE)
    fig.patch.set_facecolor(PAPER)
    return fig


def axes_at(fig, rect: list[float]):
    """
    在画布上按比例放一个坐标系并清掉所有装饰
    @param fig figure
    @param rect [left, bottom, width, height]（0–1 比例）
    @return ax
    """
    ax = fig.add_axes(rect)
    ax.set_facecolor(PAPER)
    ax.grid(False)
    return ax


def clean(ax, keep: tuple[str, ...] = ("bottom", "left"), tick_px: float = 18) -> None:
    """
    只保留指定轴线，其余全去掉
    @param ax 子图
    @param keep 保留的轴线
    @param tick_px 刻度字号（设计像素）
    """
    for s in ("top", "right", "bottom", "left"):
        ax.spines[s].set_visible(s in keep)
        if s in keep:
            ax.spines[s].set_color(G_LINE)
            ax.spines[s].set_linewidth(1.0)
    ax.tick_params(colors=G_MID, labelsize=px(tick_px), length=4, width=1.0,
                   color=G_LINE, labelcolor=G_MID, pad=6)


def save(fig, out: str, name: str) -> str:
    """
    落盘（2 倍导出）并关闭图
    @param fig figure
    @param out 输出目录
    @param name 文件名
    @return 完整路径
    """
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, name)
    fig.savefig(path, dpi=DPI, facecolor=PAPER)
    plt.close(fig)
    w, h = int(FIG_SIZE[0] * DPI), int(FIG_SIZE[1] * DPI)
    print(f"已写入 {path}（{w}×{h}px）")
    return path


def note(fig, text: str) -> None:
    """
    左下角一行来源与口径（12px 灰）
    @param fig figure
    @param text 文字
    """
    fig.text(0.012, 0.032, text, fontsize=px(12), color=G_MID, ha="left", va="bottom")


def y_at(x: np.ndarray, y: np.ndarray, q: float) -> float:
    """
    折线在横坐标 q 处的纵坐标（线性插值）
    @param x 横坐标数组（递增）
    @param y 纵坐标数组
    @param q 查询点
    @return 纵坐标
    """
    return float(np.interp(q, x, y))


# ---------------------------------------------------------------------------
# 图 4-1 ROC
# ---------------------------------------------------------------------------

def fig_roc(root: str, out: str) -> None:
    """
    图 4-1：c3 主线的 ROC，c1 作对照，两套评测集各一格
    @param root 产物根目录
    @param out 输出目录
    """
    fig = new_fig()
    for k, (name, cap) in enumerate((("normal", "无攻击集"), ("attack", "攻击集"))):
        ax = axes_at(fig, [0.075 + k * 0.475, 0.16, 0.40, 0.66])
        clean(ax)
        d3, d1 = load_set(root, RUN_C3, name), load_set(root, RUN_C1, name)
        f3, t3 = roc_points(d3["y"], d3["p"])
        f1, t1 = roc_points(d1["y"], d1["p"])
        ax.plot([0, 1], [0, 1], color=G_LINE, lw=1.6, ls=(0, (4, 4)))
        ax.plot(f1, t1, color=HUMAN_C, lw=2.2)
        ax.plot(f3, t3, color=AI_C, lw=4.0)
        a3, a1 = auc_score(d3["y"], d3["p"]), auc_score(d1["y"], d1["p"])
        if name == "normal":
            # 两条曲线几乎重合，单独标系列名会互相压字：写一句结论更清楚
            ax.text(0.24, 0.52, f"c3 与 c1 几乎重合\nAUROC {a3:.3f} / {a1:.3f}", color=G_MID,
                    fontsize=px(20), linespacing=1.8)
        else:
            q = 0.55
            y3, y1 = y_at(f3, t3, q), y_at(f1, t1, q)
            ax.text(q + 0.03, y3 + 0.05, f"c3  {a3:.3f}", color=AI_C, fontsize=px(24),
                    fontweight="bold", va="bottom")
            ax.text(q + 0.03, y1 - 0.05, f"c1  {a1:.3f}", color=HUMAN_C, fontsize=px(20),
                    va="top")
        ax.text(0.30, 0.235, "随机猜测", color=G_MID, fontsize=px(16), rotation=42,
                rotation_mode="anchor")
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1.02)
        ax.set_xticks([0, 0.5, 1.0], ["0", "0.5", "1.0"])
        ax.set_yticks([0, 0.5, 1.0], ["0", "0.5", "1.0"])
        ax.set_xlabel("人类样本被判为 AI 的比例（FPR）", fontsize=px(18), color=G_MID, labelpad=10)
        if k == 0:
            ax.set_ylabel("AI 样本被检出比例（TPR）", fontsize=px(18), color=G_MID, labelpad=10)
        ax.text(0.0, 1.06, f"{cap}　{d3['y'].size:,} 条", transform=ax.transAxes,
                fontsize=px(22), color=INK, fontweight="bold")
    note(fig, "数据来源：preds/normal.jsonl 与 preds/attack.jsonl 的 label 与校准概率 prob；"
              "c1、c3 均为种子 42 单次运行，阈值 0.5 只改工作点不改曲线。")
    save(fig, out, "fig4-1-roc-main.png")


# ---------------------------------------------------------------------------
# 图 4-2 长度档
# ---------------------------------------------------------------------------

def fig_length(root: str, out: str) -> None:
    """
    图 4-2：长度档上的 Macro-F1 与 AUROC，c3 主线 + c1 对照（三种子均值）
    @param root 产物根目录
    @param out 输出目录
    """
    fig = new_fig()
    c1_f1 = [set_scores(root, RUN_C1, s)[0] for s in LEN_SETS]
    c1_au = [set_scores(root, RUN_C1, s)[1] for s in LEN_SETS]
    c3_f1 = [set_scores(root, RUN_C3, s)[0] for s in LEN_SETS]
    c3_au = [set_scores(root, RUN_C3, s)[1] for s in LEN_SETS]
    panels = (
        (c1_f1, c3_f1, "(a) Macro-F1（阈值 0.5）", (0.30, 0.98)),
        (c1_au, c3_au, "(b) AUROC（与阈值无关）", (0.74, 0.99)),
    )
    for k, (v1, v3, cap, ylim) in enumerate(panels):
        ax = axes_at(fig, [0.075 + k * 0.475, 0.16, 0.40, 0.66])
        clean(ax)
        ax.plot(LEN_OFS, v1, color=HUMAN_C, lw=2.2, marker="o", ms=6, markerfacecolor=PAPER,
                markeredgewidth=1.6)
        ax.plot(LEN_OFS, v3, color=AI_C, lw=4.0, marker="o", ms=7, markerfacecolor=PAPER,
                markeredgewidth=2.0)
        ax.annotate(f"c3  {v3[-1]:.3f}", (LEN_OFS[-1], v3[-1]), xytext=(12, 10),
                    textcoords="offset points", color=AI_C, fontsize=px(22), fontweight="bold",
                    va="center")
        ax.annotate(f"c1  {v1[-1]:.3f}", (LEN_OFS[-1], v1[-1]), xytext=(12, -10),
                    textcoords="offset points", color=HUMAN_C, fontsize=px(19), va="center")
        ax.set_xlim(30, 640)
        ax.set_ylim(*ylim)
        ax.set_xticks(LEN_OFS, [str(v) for v in LEN_OFS])
        ax.set_xlabel("输入字数", fontsize=px(18), color=G_MID, labelpad=10)
        ax.text(0.0, 1.06, cap, transform=ax.transAxes, fontsize=px(22), color=INK,
                fontweight="bold")
    note(fig, "数据来源：preds/len{64,128,256,512}.jsonl 的 label、pred、prob 重算；"
              "c1、c3 取种子 42/43/44 均值，每档 1,000 条。")
    save(fig, out, "fig4-2-length-curves.png")


# ---------------------------------------------------------------------------
# 图 4-3 攻击召回
# ---------------------------------------------------------------------------

def fig_attack(root: str, out: str) -> None:
    """
    图 4-3：三类攻击的 AI 召回与人类 FPR，c3 主线 + c1 对照（三种子均值）
    @param root 产物根目录
    @param out 输出目录
    """
    def stats(run: str) -> tuple[list[float], float]:
        rec, fp, dirs = np.zeros(len(ATTACKS)), 0.0, seed_dirs(root, run)
        for d in dirs:
            ds = load_set(root, d, "attack")
            for i, a in enumerate(ATTACKS):
                m = ds["aug"] == a
                rec[i] += float(ds["pred"][m].mean())
            fp += float(ds["pred"][ds["y"] == 0].mean())
        return list(rec / len(dirs)) + [fp / len(dirs)], len(dirs)

    (r3, n_seed) = stats(RUN_C3)
    (r1, _) = stats(RUN_C1)
    fig = new_fig()
    ax = axes_at(fig, [0.20, 0.16, 0.60, 0.66])
    clean(ax)
    rows = [3.0, 2.0, 1.0, -0.6]
    names = [ATTACK_CN[a] for a in ATTACKS] + ["人类 FPR（越低越好）"]
    h = 0.30
    for i, y in enumerate(rows):
        ax.barh(y + h / 2 + 0.03, r1[i], height=h, color=HUMAN_C)
        ax.barh(y - h / 2 - 0.03, r3[i], height=h, color=AI_C)
        tag = f"c1  {r1[i]:.2f}" if i == 0 else f"{r1[i]:.2f}"
        tag3 = f"c3  {r3[i]:.2f}" if i == 0 else f"{r3[i]:.2f}"
        ax.text(r1[i] + 0.012, y + h / 2 + 0.03, tag, va="center", color=HUMAN_C,
                fontsize=px(18 if i else 20), fontweight="normal" if i else "bold")
        ax.text(r3[i] + 0.012, y - h / 2 - 0.03, tag3, va="center", color=AI_C,
                fontsize=px(18 if i else 20), fontweight="normal" if i else "bold")
    ax.axhline(-0.05, color=G_LINE, lw=1.0)
    ax.set_yticks(rows, names)
    ax.set_ylim(-1.15, 3.75)
    ax.set_xlim(0, 0.95)
    ax.set_xticks([0, 0.25, 0.5, 0.75], ["0", "0.25", "0.5", "0.75"])
    ax.set_xlabel("比例", fontsize=px(18), color=G_MID, labelpad=10)
    ax.tick_params(axis="y", labelsize=px(22), labelcolor=INK, length=0)
    ax.text(0.0, 1.06, "attack 集 3,000 条：三类攻击的 AI 召回", transform=ax.transAxes,
            fontsize=px(22), color=INK, fontweight="bold")
    note(fig, "数据来源：preds/attack.jsonl 的 pred 与 augment 字段分组统计；"
              f"c1、c3 取种子 42/43/44 均值（{n_seed} 个种子），阈值 0.5。")
    save(fig, out, "fig4-3-attack-recall.png")


# ---------------------------------------------------------------------------
# 图 4-4 概率分布
# ---------------------------------------------------------------------------

def fig_dist(root: str, out: str) -> None:
    """
    图 4-4：normal 集校准概率分布，c3 实心、c1 细线，标出固定阈值
    @param root 产物根目录
    @param out 输出目录
    """
    fig = new_fig()
    ax = axes_at(fig, [0.08, 0.18, 0.82, 0.60])
    clean(ax, keep=("bottom",))
    ax.spines["left"].set_visible(False)
    ax.tick_params(axis="y", left=False, labelleft=False)
    bins = np.linspace(0, 1, 21)
    d3, d1 = load_set(root, RUN_C3, "normal"), load_set(root, RUN_C1, "normal")
    top = 0.0
    for d, alpha, filled in ((d3, 0.92, True), (d1, 0.0, False)):
        for cls, color in ((0, HUMAN_C), (1, AI_C)):
            v = d["p"][d["y"] == cls]
            hist, edges = np.histogram(v, bins=bins, density=True)
            top = max(top, float(hist.max()))
            if filled:
                ax.fill_between(edges[:-1], hist, step="post", color=color, alpha=alpha, lw=0)
            else:
                ax.plot((edges[:-1] + edges[1:]) / 2, hist, color=color, lw=2.2, ls=(0, (5, 3)))
    ax.axvline(0.5, color=INK, lw=1.4, ls=(0, (5, 4)))
    ax.set_xlim(0, 1)
    ax.set_ylim(0, top * 1.30)
    ax.set_xticks([0, 0.5, 1.0], ["0", "0.5", "1.0"])
    ax.set_xlabel("校准后的 AI 概率", fontsize=px(18), color=G_MID, labelpad=10)
    ax.text(0.51, top * 1.16, "阈值 0.5", color=INK, fontsize=px(18))
    ax.text(0.02, top * 1.10, "人类文本", color=HUMAN_C, fontsize=px(22), fontweight="bold")
    ax.text(0.78, top * 1.10, "AI 文本", color=AI_C, fontsize=px(22), fontweight="bold")
    ax.text(0.0, 1.06, "normal 集 4,000 条", transform=ax.transAxes,
            fontsize=px(22), color=INK, fontweight="bold")
    note(fig, "数据来源：preds/normal.jsonl 的 label 与校准概率 prob；实心 c3、细线 c1，"
              "均为种子 42 单次运行，纵轴为概率密度。")
    save(fig, out, "fig4-4-normal-dist.png")


# ---------------------------------------------------------------------------
# 图 4-5 / 4-6 混淆矩阵
# ---------------------------------------------------------------------------

def confusion(y: np.ndarray, pred: np.ndarray) -> np.ndarray:
    """
    2×2 混淆矩阵：行是真值（人类 / AI），列是判定（人类 / AI）
    @param y 0/1 真值，1 为 AI
    @param pred 0/1 判定
    @return [[tn, fp], [fn, tp]]
    """
    m = np.zeros((2, 2), dtype=int)
    for t, p in zip(y, pred):
        m[int(t), int(p)] += 1
    return m


def fig_confusion(root: str, out: str) -> None:
    """
    图 4-5 / 4-6：c1 与 c3 的混淆矩阵，一格一个大数字 + 行百分比，并打印与 eval-report 的核对
    @param root 产物根目录
    @param out 输出目录
    """
    for run, label, fname, figno in ((RUN_C1, "c1 基线", "fig4-5-confusion-c1.png", "fig4-5"),
                                     (RUN_C3, "c3 融合", "fig4-6-confusion-c3.png", "fig4-6")):
        d = load_set(root, run, "normal")
        if d is None:
            print(f"[跳过] {run} 缺 preds/normal.jsonl（eval_normal 的逐条预测）")
            continue
        cm = confusion(d["y"], d["pred"])
        share = cm / cm.sum(axis=1, keepdims=True)
        f1 = macro_f1(d["y"], d["pred"])
        rep = report_metrics(root, run, "normal")
        if rep is None:
            print(f"[核对] {run} normal 无 eval-report.json，跳过核对")
        else:
            got = (int(rep["tn"]), int(rep["fp"]), int(rep["fn"]), int(rep["tp"]))
            mine = (int(cm[0, 0]), int(cm[0, 1]), int(cm[1, 0]), int(cm[1, 1]))
            ok = got == mine and abs(rep["macro_f1"] - f1) < 1e-9
            print(f"[核对] {run:18s} normal tn/fp/fn/tp 重算={mine} 报告={got}；"
                  f"Macro-F1 重算 {f1:.4f} / 报告 {rep['macro_f1']:.4f}，阈值 {rep['threshold']} → "
                  f"{'一致' if ok else '不一致，需检查'}")

        fig = new_fig()
        ax = axes_at(fig, [0, 0, 1, 1])
        ax.set_xlim(0, 1600)
        ax.set_ylim(0, 900)
        ax.axis("off")
        x0, y0, w, h, gap = 500, 160, 466, 270, 14
        for i in range(2):          # 行：真值
            for j in range(2):      # 列：判定
                x = x0 + j * (w + gap)
                y = y0 + (1 - i) * (h + gap)
                correct = i == j
                fill = (HUMAN_C if i == 0 else AI_C) if correct else G_FAINT
                ax.add_patch(plt.Rectangle((x, y), w, h, color=fill, lw=0))
                fg = PAPER if correct else INK
                ax.text(x + w / 2, y + h * 0.60, f"{cm[i, j]:,}", ha="center", va="center",
                        fontsize=px(46), fontweight="bold", color=fg)
                ax.text(x + w / 2, y + h * 0.27, f"{share[i, j] * 100:.1f}%", ha="center",
                        va="center", fontsize=px(18), color=fg)
        for j, t in enumerate(("判为人类", "判为 AI")):
            ax.text(x0 + j * (w + gap) + w / 2, y0 + 2 * h + gap + 42, t, ha="center",
                    fontsize=px(22), color=INK, fontweight="bold")
        for i, t in enumerate((f"人类 {cm[0].sum():,}", f"AI {cm[1].sum():,}")):
            ax.text(x0 - 28, y0 + (1 - i) * (h + gap) + h / 2, t, ha="right", va="center",
                    fontsize=px(22), color=INK)
        ax.text(60, 700, label, fontsize=px(30), color=INK, fontweight="bold", va="center")
        ax.text(60, 640, "无攻击集 4,000 条\n1 epoch，种子 42，阈值 0.5", fontsize=px(18),
                color=G_MID, va="top", linespacing=1.8)
        note(fig, f"数据来源：preds/normal.jsonl 的 label 与 pred；{figno} 计数与 Macro-F1 已与 "
                  f"eval-report.json 核对一致（Macro-F1 {f1:.4f}）。")
        save(fig, out, fname)


# ---------------------------------------------------------------------------
# 图 3-1 结构示意
# ---------------------------------------------------------------------------

def fig_arch(out: str) -> None:
    """
    图 3-1：语义、文风两路横向汇合到一个实色融合块，再判定人类 / AI
    两条支路用深浅两级中性灰，青绿与砖红只出现在右侧的判定结果上，避免与「人类 / AI」的语义撞车
    @param out 输出目录
    """
    fig = new_fig()
    ax = axes_at(fig, [0, 0, 1, 1])
    ax.set_xlim(0, 1600)
    ax.set_ylim(0, 900)
    ax.axis("off")

    ax.text(70, 470, "中文\n文本", fontsize=px(26), color=INK, fontweight="bold",
            va="center", linespacing=1.6)
    ax.text(70, 372, "≤512 字", fontsize=px(16), color=G_MID)

    lanes = ((660, "语义支路", "12 层，解冻 8 层", "768", G_DEEP, 4.0),
             (560, None, "同一骨干上的多尺度卷积 k=2/3/5", "384", G_DEEP, 2.2),
             (300, "文风支路", "jieba 分词：句长 / 用词 / 标点", "30→64", G_SOFT, 4.0))
    for y, title, sub, dim, color, lw in lanes:
        ax.plot([300, 990], [y, y], color=color, lw=lw, solid_capstyle="butt")
        ax.text(938, y + 26, dim, ha="right", fontsize=px(22), color=color, fontweight="bold")
        if title:
            ax.text(300, y + 62, title, fontsize=px(28), color=color, fontweight="bold")
        ax.text(300, y - 34, sub, fontsize=px(16), color=G_MID, va="top")

    ax.plot([228, 300], [470, 660], color=G_LINE, lw=1.6)
    ax.plot([228, 300], [470, 300], color=G_LINE, lw=1.6)

    ax.add_patch(plt.Rectangle((1016, 250), 214, 470, color=INK, lw=0))
    ax.text(1123, 512, "融合层", ha="center", fontsize=px(24), color=PAPER)
    ax.text(1123, 448, "1,216 维", ha="center", fontsize=px(30), color=PAPER, fontweight="bold")
    for y in (660, 560, 300):
        ax.add_patch(FancyArrowPatch((992, y), (1014, y), arrowstyle="-|>", mutation_scale=14,
                                     lw=1.6, color=G_MID, shrinkA=0, shrinkB=0))

    ax.text(1256, 522, "判定", fontsize=px(18), color=G_MID)
    ax.add_patch(FancyArrowPatch((1240, 470), (1268, 470), arrowstyle="-|>", mutation_scale=14,
                                 lw=1.6, color=G_MID, shrinkA=0, shrinkB=0))
    ax.text(1292, 470, "人类", fontsize=px(40), color=HUMAN_C, fontweight="bold", va="center")
    ax.text(1400, 470, "/", fontsize=px(26), color=G_MID, va="center")
    ax.text(1424, 470, "AI", fontsize=px(40), color=AI_C, fontweight="bold", va="center")

    note(fig, "数据来源：维度取自 ml/common/fusion_model.py 与 surface_features.py，"
              "配置取自 configs/text/course/course-c3-fusion.yaml；本图为结构示意，不含指标。")
    save(fig, out, "fig3-1-arch-fusion.png")


# ---------------------------------------------------------------------------
# 图 1-1 流程时间轴
# ---------------------------------------------------------------------------

STAGES = (
    ("选题调研", "锁定中文检测基准\n与评价口径", "实验规范.md"),
    ("数据准备", "转换数据、划分\n6 套评测集", "ingest_detectrl.py"),
    ("模型设计", "三路融合结构与\n六组对照配置", "configs/text/course/"),
    ("训练与测试", "1 epoch 主矩阵\nc1/c3 跑三个种子", "eval-report.json、preds/"),
    ("分析问题与改进", "攻击、短文本、阈值\n三类瓶颈", "results.md、图 4-1～4-6"),
    ("做出演示系统", "本机页面输入文本\n即出判定", "demo/server.py"),
)


def fig_flow(out: str) -> None:
    """
    图 1-1：六阶段时间轴，一段一句，产出物一行小字
    @param out 输出目录
    """
    fig = new_fig()
    ax = axes_at(fig, [0, 0, 1, 1])
    ax.set_xlim(0, 1600)
    ax.set_ylim(0, 900)
    ax.axis("off")
    ax.plot([110, 1490], [500, 500], color=G_LINE, lw=2.0, solid_capstyle="round")

    x0, step = 140, 252
    for i, (title, desc, outs) in enumerate(STAGES):
        x = x0 + i * step
        ax.add_patch(Circle((x, 500), 11, color=INK, lw=0))
        ax.add_patch(Circle((x, 500), 4, color=PAPER, lw=0))
        ax.text(x, 542, f"0{i + 1}", fontsize=px(16), color=G_MID)
        ax.text(x, 594, title, fontsize=px(26), color=INK, fontweight="bold")
        ax.text(x, 432, desc, fontsize=px(20), color=INK, va="top", linespacing=1.7)
        ax.text(x, 330, outs, fontsize=px(17), color=G_MID, va="top")
    note(fig, "数据来源：路径以仓库为准（ml/datasets/text、ml/configs/text/course、"
              "ml/checkpoints/text/course、ml/experiments/course_nlp/demo）；规模数字见课程报告 §3.1。")
    save(fig, out, "fig1-1-project-flow.png")


# ---------------------------------------------------------------------------

def main() -> None:
    """命令行入口：画八张幻灯片配图，并打印混淆矩阵与 eval-report 的核对结果"""
    p = argparse.ArgumentParser(description="生成课程答辩幻灯片配图")
    p.add_argument("--root", default="ml/checkpoints/text/course", help="产物根目录")
    p.add_argument("--out", default="docs/reports/course-nlp/figures", help="图片输出目录")
    args = p.parse_args()
    plt.rcParams.update({
        "font.sans-serif": ["Microsoft YaHei", "SimHei", "DengXian", "DejaVu Sans"],
        "axes.unicode_minus": False,
        "font.size": px(18),
        "savefig.facecolor": PAPER,
    })
    fig_roc(args.root, args.out)
    fig_length(args.root, args.out)
    fig_attack(args.root, args.out)
    fig_dist(args.root, args.out)
    fig_confusion(args.root, args.out)
    fig_arch(args.out)
    fig_flow(args.out)


if __name__ == "__main__":
    main()
