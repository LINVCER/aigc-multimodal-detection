"""
课程实验公共评测工具：b / z 系列共用，保证与 ml.evaluation.text.eval 的 eval-report 字段一致
=====================================================================================

- youden_threshold：在 val 上取 Youden 阈值（分数无界，不截断）
- set_metrics：单个评测集的 Macro-F1 / AUROC / TPR@FPR，并按 augment 分组
- evaluate_scores：val 定阈值 → 多套评测集出报告
"""
from __future__ import annotations

import json
import os
from typing import Sequence

import numpy as np

from ml.training.text.calibration import auroc, binary_metrics, roc_curve, tpr_at_fpr

__all__ = ["youden_threshold", "set_metrics", "build_report", "dump_json"]


def youden_threshold(scores: np.ndarray, labels: np.ndarray) -> float:
    """
    Youden 阈值（TPR − FPR 最大处）；分数可以无界，不做 [0,1] 截断
    @param scores 越大越像 AI 的分数
    @param labels 0/1 标签
    @return 判 AI 的阈值（score >= 阈值 判 AI）
    """
    fpr, tpr, thr = roc_curve(scores, labels)
    j = int(np.argmax(tpr - fpr))
    if not np.isfinite(thr[j]):    # 最优点落在"全判人类"端：阈值取最大分数之上
        return float(np.max(scores) + 1e-6)
    return float(thr[j])


def set_metrics(scores: np.ndarray, labels: np.ndarray, threshold: float, augments: Sequence[str]) -> dict:
    """
    单个评测集的指标，含按 augment 分组（attack 集看三种攻击各自的影响）
    @param scores 越大越像 AI 的分数
    @param labels 0/1 标签
    @param threshold 判定阈值（只能来自 val）
    @param augments 与样本同序的 augment 类型
    @return 指标字典，字段与 eval.py 的 eval-report 对齐
    """
    s, y = np.asarray(scores, dtype=np.float64), np.asarray(labels).astype(int)
    m = binary_metrics(s, y, threshold)
    m.update({"n": int(len(y)), "n_ai": int(y.sum()), "n_human": int(len(y) - y.sum()),
              "auroc": auroc(s, y), "threshold": float(threshold)})
    for t in (0.01, 0.05):
        m[f"tpr_at_fpr_{int(t * 100)}pct"] = tpr_at_fpr(s, y, t)[0]
    aug = np.asarray(list(augments))
    m["by_augment"] = {}
    for a in sorted(set(aug.tolist())):
        idx = np.where(aug == a)[0]
        gm = binary_metrics(s[idx], y[idx], threshold)
        gm["n"] = int(len(idx))
        if y[idx].min() != y[idx].max():
            gm["auroc"] = auroc(s[idx], y[idx])
        m["by_augment"][a] = gm
    return m


def build_report(version: str, threshold_key: str, threshold: float, val: tuple, sets: dict[str, tuple],
                 extra: dict | None = None) -> dict:
    """
    组装一份 eval-report
    @param version 版本号（course-<编号>）
    @param threshold_key 阈值来源说明，如 default / youden_val
    @param threshold 判定阈值
    @param val (scores, labels, augments) 验证集
    @param sets {评测集名: (scores, labels, augments)}
    @param extra 附加字段（方法说明、超参等）
    @return 报告字典
    """
    report = {"version": version, "threshold_key": threshold_key, "threshold": float(threshold), **(extra or {}),
              "val": set_metrics(*val[:2], threshold, val[2]), "sets": {}}
    for name, (s, y, a) in sets.items():
        report["sets"][name] = set_metrics(s, y, threshold, a)
    return report


def dump_json(obj: dict, path: str) -> None:
    """
    以 UTF-8 / LF 写 JSON，目录不存在时自动创建
    @param obj 可序列化对象
    @param path 输出路径
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, default=float)
