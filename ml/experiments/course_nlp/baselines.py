"""
传统基线（b 系列）：TF-IDF + LR / TF-IDF + 线性 SVM / 30 维文体特征 + LR
======================================================================

- 训练样本与微调模型完全相同：读取课程配置（默认 course-c3-fusion.yaml）的 data 段，
  用同一个 scenario_balanced_sampler 和 sample_seed 采样（实验规范 §1）。
- TF-IDF 词表、文体特征标准化器只在训练集上拟合；超参 C 只在 val 上按 AUROC 选（与微调的 metric_for_best 一致）。
- 阈值（实验规范 §2.3）：主结果用默认决策边界（LR 概率 0.5 / SVM 间隔 0），补充报告 val 上的 Youden 阈值。

用法::

    python -m ml.experiments.course_nlp.baselines \\
        --config ml/configs/text/course/course-c3-fusion.yaml \\
        --evalset-dir ml/datasets/text/data/detectrl/evalsets --out ml/checkpoints/text/course

产出：<out>/<编号>/{eval-report.json, eval-report.youden.json, metrics.json, config.snapshot.yaml, run-meta.json}
"""
from __future__ import annotations

import argparse
import glob
import logging
import os
import time

import numpy as np
import yaml

from ml.common.run_meta import write_run_meta
from ml.common.surface_features import SURFACE_TOKENIZER, extract_surface_features_batch, require_jieba
from ml.experiments.course_nlp.report import build_report, dump_json, youden_threshold
from ml.training.text.calibration import auroc
from ml.training.text.data import augment_mix_sampler, load_jsonl, scenario_balanced_sampler

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("baselines")

# TF-IDF 参数写死（实验规范 §5.2），不参与调参
TFIDF_PARAMS = {"analyzer": "char", "ngram_range": (1, 3), "min_df": 2, "max_features": 200_000,
                "sublinear_tf": True, "dtype": np.float32}
C_GRID = (0.1, 1.0, 10.0)
METHODS = ("b1-tfidf-lr", "b2-tfidf-svm", "b3-surface-lr")


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

def load_course_data(cfg: dict, evalset_dir: str) -> tuple[list, list, dict[str, list]]:
    """
    按课程配置加载训练 / 验证 / 评测样本；训练集采样逻辑与 train.py 完全一致
    @param cfg 课程配置字典（取 data 与 train.seed）
    @param evalset_dir 评测集目录（eval_*.jsonl）
    @return (训练样本, 验证样本, {评测集名: 样本})
    """
    dcfg, tcfg = cfg["data"], cfg["train"]
    sample_seed = int(dcfg.get("sample_seed", tcfg.get("seed", 42)))
    min_chars = int(dcfg.get("min_chars", 120))
    train_raw = load_jsonl(dcfg["train_jsonl"], min_chars=min_chars)
    if dcfg.get("augment_mix"):
        train_raw = augment_mix_sampler(train_raw, dcfg["augment_mix"], seed=sample_seed)
    train = scenario_balanced_sampler(train_raw, dcfg.get("scenario_mix", {}), total=dcfg.get("train_total"),
                                      seed=sample_seed)
    val = load_jsonl(dcfg["val_jsonl"], min_chars=min_chars)
    evals = {os.path.basename(f)[len("eval_"):-len(".jsonl")]: load_jsonl(f, min_chars=0)
             for f in sorted(glob.glob(os.path.join(evalset_dir, "eval_*.jsonl")))}
    if not evals:
        raise SystemExit(f"{evalset_dir} 下没有 eval_*.jsonl，先执行 course_nlp.sh data")
    log.info("train=%d（AI %d）val=%d sample_seed=%d evalsets=%s", len(train), sum(s.label for s in train),
             len(val), sample_seed, {k: len(v) for k, v in evals.items()})
    return train, val, evals


def texts_labels(samples: list) -> tuple[list[str], np.ndarray, list[str]]:
    """
    拆出文本、标签、augment
    @param samples TextSample 列表
    @return (文本列表, 标签数组, augment 列表)
    """
    return [s.text for s in samples], np.asarray([s.label for s in samples]), [s.augment for s in samples]


# ---------------------------------------------------------------------------
# 训练与评测
# ---------------------------------------------------------------------------

def make_clf(kind: str, c: float):
    """
    构造分类器
    @param kind lr / svm
    @param c 正则化系数的倒数
    @return 未训练的 sklearn 分类器
    """
    from sklearn.linear_model import LogisticRegression
    from sklearn.svm import LinearSVC
    if kind == "lr":
        # lbfgs 在 sklearn 1.5（远程锁定版本）与 1.10+ 都可用；liblinear 在 1.10 起已弃用
        return LogisticRegression(C=c, max_iter=3000, solver="lbfgs")
    return LinearSVC(C=c, max_iter=5000)


def clf_scores(clf, x) -> np.ndarray:
    """
    统一取"越大越像 AI"的分数：LR 用概率，SVM 用决策间隔
    @param clf 已训练分类器
    @param x 特征矩阵
    @return 一维分数
    """
    if hasattr(clf, "predict_proba"):
        return clf.predict_proba(x)[:, 1]
    return clf.decision_function(x)


def run_method(code: str, kind: str, feats: dict, ys: dict, augs: dict, out_dir: str, params: dict,
               feat_time: float = 0.0) -> dict:
    """
    在 val 上网格搜索 C，用最优 C 评测并写全部产物
    @param code 实验编号，如 b1-tfidf-lr
    @param kind lr / svm
    @param feats {"train"/"val"/评测集名: 特征矩阵}
    @param ys 同键的标签
    @param augs 同键的 augment 列表
    @param out_dir 产物根目录
    @param params 写入快照的特征参数
    @param feat_time 特征提取耗时（秒），计入总耗时；多个方法共用同一份特征时各自都计入
    @return metrics 字典
    """
    t0 = time.time()
    grid = []
    best = None
    for c in C_GRID:
        clf = make_clf(kind, c).fit(feats["train"], ys["train"])
        val_auc = auroc(clf_scores(clf, feats["val"]), ys["val"])
        grid.append({"C": c, "val_auroc": val_auc})
        log.info("[%s] C=%-5g val_auroc=%.4f", code, c, val_auc)
        if best is None or val_auc > best[0]:
            best = (val_auc, c, clf)
    _, best_c, clf = best
    default_thr = 0.5 if kind == "lr" else 0.0
    s_val = clf_scores(clf, feats["val"])
    youden = youden_threshold(s_val, ys["val"])
    sets = {k: (clf_scores(clf, feats[k]), ys[k], augs[k]) for k in feats if k not in ("train", "val")}
    val = (s_val, ys["val"], augs["val"])
    dst = os.path.join(out_dir, code)
    extra = {"method": code, "C": best_c, "score": "probability" if kind == "lr" else "margin"}
    rep = build_report(f"course-{code}", "default", default_thr, val, sets, extra)
    dump_json(rep, os.path.join(dst, "eval-report.json"))
    dump_json(build_report(f"course-{code}", "youden", youden, val, sets, extra),
              os.path.join(dst, "eval-report.youden.json"))
    metrics = {"val": rep["val"], "grid": grid, "best_C": best_c, "metric_for_best": "val_auroc",
               "thresholds": {"default": default_thr, "youden": youden},
               "train_samples": int(len(ys["train"])), "feature_time_sec": round(feat_time, 1),
               "train_time_sec": round(time.time() - t0 + feat_time, 1)}
    dump_json(metrics, os.path.join(dst, "metrics.json"))
    with open(os.path.join(dst, "config.snapshot.yaml"), "w", encoding="utf-8", newline="\n") as f:
        yaml.safe_dump({"version": f"course-{code}", "classifier": kind, "C_grid": list(C_GRID), "best_C": best_c,
                        **params}, f, allow_unicode=True, sort_keys=False)
    write_run_meta(dst, {"stage": "baseline", "version": f"course-{code}", "train_time_sec": metrics["train_time_sec"],
                         "train_samples": metrics["train_samples"]})
    log.info("[%s] best C=%g | %s", code, best_c,
             " ".join(f"{k}:F1={v['macro_f1']:.4f}/AUC={v['auroc']:.4f}" for k, v in rep["sets"].items()))
    return metrics


def main() -> None:
    """命令行入口"""
    p = argparse.ArgumentParser(description="b 系列传统基线")
    p.add_argument("--config", default="ml/configs/text/course/course-c3-fusion.yaml", help="取 data 段与采样种子")
    p.add_argument("--evalset-dir", default="ml/datasets/text/data/detectrl/evalsets")
    p.add_argument("--out", default="ml/checkpoints/text/course")
    p.add_argument("--only", default=",".join(METHODS), help="逗号分隔的编号子集")
    p.add_argument("--train-jsonl", default=None, help="冒烟用：覆盖配置里的训练集路径")
    p.add_argument("--val-jsonl", default=None, help="冒烟用：覆盖配置里的验证集路径")
    p.add_argument("--train-total", type=int, default=None, help="冒烟用：覆盖 train_total")
    args = p.parse_args()

    with open(args.config, encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    for key, val in (("train_jsonl", args.train_jsonl), ("val_jsonl", args.val_jsonl), ("train_total", args.train_total)):
        if val is not None:
            cfg["data"][key] = val
    only = [m.strip() for m in args.only.split(",") if m.strip()]
    unknown = set(only) - set(METHODS)
    if unknown:
        raise SystemExit(f"未知编号 {sorted(unknown)}，可选 {METHODS}")

    train, val, evals = load_course_data(cfg, args.evalset_dir)
    splits = {"train": train, "val": val, **evals}
    texts, ys, augs = {}, {}, {}
    for k, v in splits.items():
        texts[k], ys[k], augs[k] = texts_labels(v)
    common = {"config": args.config, "sample_seed": int(cfg["data"].get("sample_seed", cfg["train"].get("seed", 42))),
              "train_total": cfg["data"].get("train_total")}

    if any(m.startswith(("b1", "b2")) for m in only):
        from sklearn.feature_extraction.text import TfidfVectorizer
        t0 = time.time()
        vec = TfidfVectorizer(**TFIDF_PARAMS)
        x = {"train": vec.fit_transform(texts["train"])}          # 只在训练集上拟合词表
        x.update({k: vec.transform(texts[k]) for k in splits if k != "train"})
        feat_time = time.time() - t0
        log.info("TF-IDF 词表 %d 维，耗时 %.1fs", len(vec.vocabulary_), feat_time)
        # 快照里去掉不可序列化的 dtype，元组转列表
        tfidf_snap = {k: v for k, v in TFIDF_PARAMS.items() if k not in ("dtype", "ngram_range")}
        tfidf_snap["ngram_range"] = list(TFIDF_PARAMS["ngram_range"])
        params = {**common, "features": "tfidf", "tfidf": tfidf_snap}
        if "b1-tfidf-lr" in only:
            run_method("b1-tfidf-lr", "lr", x, ys, augs, args.out, params, feat_time)
        if "b2-tfidf-svm" in only:
            run_method("b2-tfidf-svm", "svm", x, ys, augs, args.out, params, feat_time)

    if "b3-surface-lr" in only:
        from sklearn.preprocessing import StandardScaler
        require_jieba("b3 文体特征基线")
        t0 = time.time()
        raw = {k: extract_surface_features_batch(texts[k]) for k in splits}
        scaler = StandardScaler().fit(raw["train"])                # 只在训练集上拟合
        x = {k: scaler.transform(v) for k, v in raw.items()}
        feat_time = time.time() - t0
        log.info("文体特征 %d 维，耗时 %.1fs", x["train"].shape[1], feat_time)
        run_method("b3-surface-lr", "lr", x, ys, augs, args.out, {**common, "features": "surface",
                                                                  "surface_dim": int(x["train"].shape[1]),
                                                                  "surface_tokenizer": SURFACE_TOKENIZER},
                   feat_time)


if __name__ == "__main__":
    main()
