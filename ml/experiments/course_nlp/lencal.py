"""
f3-lencal：长度分档校准（后处理，不训练）
========================================

动机：c 系列在 len64 / len128 上 AUROC 约 0.80–0.90，Macro-F1 却只有 0.34–0.60，
说明短文本的分数整体偏移、一个全局阈值不适用，而不是模型分不开。

做法（只用 val，不碰测试集，实验规范 §1 / §2.3）：
1. 把 val 文本截成多个长度的前缀副本（与 f2 的截断方式一致），原文也按自身长度归入最近的档；
2. 每档先抽成 AI : 人类 = 1 : 1（与训练集 1:1 采样一致，同时消除 val 中 AI 约 61% 带来的先验偏差）；
3. 每档在模型 logit 上单独拟合温度缩放 + Platt（与训练时 calibrate() 同一实现）；
4. 推理时按文本字数取对数距离最近的档，用该档参数得到概率，阈值固定 0.5。
样本不足的档回退到相邻有参数的档；都没有时回退到 checkpoint 自带的全局校准。

用法::

    python -m ml.experiments.course_nlp.lencal --checkpoint ml/checkpoints/text/course/c3-fusion/best.pth \\
        --val-jsonl ml/datasets/text/data/detectrl/val.jsonl --evalset-dir ml/datasets/text/data/detectrl/evalsets

产出（默认在 checkpoint 同目录）：eval-report.lencal.json（字段与 eval-report 一致，extra 中记录各档参数）、
run-meta.lencal.json。主结果仍按实验规范 §2.3 报告，本方法作为 f 系列改进单独报告。
"""
from __future__ import annotations

import argparse
import dataclasses
import glob
import logging
import math
import os
import random
import time

import numpy as np
import torch

from ml.common.run_meta import write_run_meta
from ml.experiments.course_nlp.report import build_report, dump_json

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("lencal")

BUCKETS = (32, 48, 64, 96, 128, 192, 256, 384, 512, 768)   # 档位（字数），按对数距离归档
MIN_PER_CLASS = 100                                        # 每档每类至少这么多条才单独拟合
MAX_PER_CLASS = 1000                                       # 每档每类最多取这么多条，控制推理量


def nearest_bucket(n_chars: int) -> int:
    """
    文本字数 → 对数距离最近的档位
    @param n_chars 字数
    @return 档位（BUCKETS 中的一个）
    """
    x = math.log(max(n_chars, 1))
    return min(BUCKETS, key=lambda b: abs(math.log(b) - x))


def build_bucket_samples(val: list, seed: int = 42) -> dict[int, list]:
    """
    由 val 构造各档样本：原文归入自身长度的档，另外截出比原文短的各档前缀；每档抽成 1:1
    @param val val 样本（TextSample）
    @param seed 抽样种子
    @return {档位: [TextSample...]}
    """
    raw: dict[int, list] = {b: [] for b in BUCKETS}
    for s in val:
        n = len(s.text)
        raw[nearest_bucket(n)].append(s)
        for b in BUCKETS:
            if b < n * 0.9 and nearest_bucket(n) != b:      # 只截比原文明显短的档，避免与原文重复
                raw[b].append(dataclasses.replace(s, text=s.text[:b]))
    rng = random.Random(seed)
    out = {}
    for b, items in raw.items():
        ai = [s for s in items if s.label == 1]
        hu = [s for s in items if s.label == 0]
        k = min(len(ai), len(hu), MAX_PER_CLASS)
        out[b] = rng.sample(ai, k) + rng.sample(hu, k) if k else []
    return out


def fit_buckets(det, buckets: dict[int, list], device: torch.device, batch_size: int,
                temperature_max_iter: int, platt_c: float) -> dict[int, dict]:
    """
    逐档在模型 logit 上拟合温度 + Platt
    @param det 已加载的检测器
    @param buckets build_bucket_samples 的结果
    @param device 推理设备
    @param batch_size 推理 batch
    @param temperature_max_iter 温度拟合迭代上限（与训练配置一致）
    @param platt_c Platt 正则系数（与训练配置一致）
    @return {档位: {temperature, platt_a, platt_b, n_per_class, fallback}}
    """
    from ml.evaluation.text.eval import predict
    from ml.training.text.calibration import calibrate

    params: dict[int, dict] = {}
    for b in BUCKETS:
        items = buckets[b]
        k = len(items) // 2
        if k < MIN_PER_CLASS:
            params[b] = {"n_per_class": k, "fallback": True}
            continue
        pred = predict(det, items, device, batch_size, tag=f"val@{b}")
        cp, _ = calibrate(pred["logits"], pred["labels"], temperature_max_iter, platt_c)
        params[b] = {"temperature": cp.temperature, "platt_a": cp.platt_a, "platt_b": cp.platt_b,
                     "ece_before": cp.ece_before, "ece_after": cp.ece_after, "n_per_class": k, "fallback": False}
        log.info("档 %4d 字：n=%d×2 T=%.3f a=%.3f b=%.3f ECE %.4f→%.4f", b, k, cp.temperature, cp.platt_a,
                 cp.platt_b, cp.ece_before, cp.ece_after)
    _fill_fallbacks(params, det)
    return params


def _fill_fallbacks(params: dict[int, dict], det) -> None:
    """
    样本不足的档借用对数距离最近的已拟合档；全部不足时用 checkpoint 自带的全局校准
    @param params fit_buckets 中间结果（原地补全）
    @param det 已加载的检测器
    """
    fitted = [b for b in BUCKETS if not params[b]["fallback"]]
    for b in BUCKETS:
        if not params[b]["fallback"]:
            continue
        if fitted:
            src = min(fitted, key=lambda f: abs(math.log(f) - math.log(b)))
            params[b].update({k: params[src][k] for k in ("temperature", "platt_a", "platt_b")}, borrowed_from=src)
        else:
            params[b].update(temperature=det.temperature, platt_a=det.platt_a, platt_b=det.platt_b,
                             borrowed_from="checkpoint")
        log.info("档 %4d 字样本不足（每类 %d），借用 %s 的参数", b, params[b]["n_per_class"], params[b]["borrowed_from"])


def bucket_probs(logits: np.ndarray, lengths: list[int], params: dict[int, dict]) -> np.ndarray:
    """
    按文本长度选档并计算校准后概率
    @param logits AI logit（logits[:, 1]，与 eval.py 同口径）
    @param lengths 对应文本字数
    @param params 各档参数
    @return 校准后 AI 概率
    """
    from ml.training.text.calibration import CalibrationParams, apply_calibration

    out = np.empty(len(logits), dtype=np.float64)
    for i, (z, n) in enumerate(zip(logits, lengths)):
        p = params[nearest_bucket(n)]
        out[i] = apply_calibration(np.asarray([z]), CalibrationParams(p["temperature"], p["platt_a"], p["platt_b"]))[0]
    return out


def main() -> None:
    """命令行入口"""
    ap = argparse.ArgumentParser(description="f3-lencal 长度分档校准（后处理）")
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--val-jsonl", default="ml/datasets/text/data/detectrl/val.jsonl")
    ap.add_argument("--evalset-dir", default="ml/datasets/text/data/detectrl/evalsets")
    ap.add_argument("--out", default=None, help="默认 checkpoint 同目录 eval-report.lencal.json")
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--seed", type=int, default=42, help="每档 1:1 抽样的种子")
    ap.add_argument("--temperature-max-iter", type=int, default=200)
    ap.add_argument("--platt-c", type=float, default=1.0)
    args = ap.parse_args()

    from ml.common.checkpoint import load_detector_from_checkpoint
    from ml.evaluation.text.eval import predict
    from ml.training.text.data import load_jsonl

    t0 = time.time()
    device = torch.device(args.device)
    det = load_detector_from_checkpoint(args.checkpoint, device=device)
    val = load_jsonl(args.val_jsonl, min_chars=0)
    buckets = build_bucket_samples(val, args.seed)
    log.info("各档样本（每类）：%s", {b: len(v) // 2 for b, v in buckets.items()})
    params = fit_buckets(det, buckets, device, args.batch_size, args.temperature_max_iter, args.platt_c)

    def run(samples: list, tag: str) -> tuple:
        """
        预测一组样本并按档校准
        @param samples 样本
        @param tag 日志标签
        @return (概率, 标签, augment 列表)
        """
        pred = predict(det, samples, device, args.batch_size, tag=tag)
        probs = bucket_probs(pred["logits"], [len(s.text) for s in samples], params)
        return probs, pred["labels"], [s.augment for s in samples]

    files = sorted(glob.glob(os.path.join(args.evalset_dir, "eval_*.jsonl")))
    if not files:
        raise SystemExit(f"{args.evalset_dir} 下没有 eval_*.jsonl")
    sets = {os.path.basename(f)[len("eval_"):-len(".jsonl")]: run(load_jsonl(f, min_chars=0), os.path.basename(f))
            for f in files}
    version = f"{det.hparams.get('version') or 'course'}+lencal"
    report = build_report(version, "lencal_0_5", 0.5, run(val, "val"), sets,
                          extra={"method": "f3-lencal", "checkpoint": args.checkpoint, "seed": args.seed,
                                 "buckets": {str(b): p for b, p in params.items()}})
    out = args.out or os.path.join(os.path.dirname(args.checkpoint) or ".", "eval-report.lencal.json")
    dump_json(report, out)
    write_run_meta(os.path.dirname(out) or ".", {"stage": "lencal", "checkpoint": args.checkpoint,
                                                 "lencal_time_sec": round(time.time() - t0, 1)},
                   filename="run-meta.lencal.json")
    log.info("全部完成：%s | %s", out, " ".join(f"{k}:F1={v['macro_f1']:.4f}/AUC={v['auroc']:.4f}"
                                              for k, v in report["sets"].items()))


if __name__ == "__main__":
    main()
