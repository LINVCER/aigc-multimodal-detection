"""
f5-mil：句级多示例打分（后处理，不训练，只作用于 f4 系列；实验规范 §3.2、§2.3）
============================================================================

做法：
1. 整篇只做一次前向，分词和截断与 eval 完全相同；
2. 按 。！？； 切句：连续的句末标点、紧随其后的右引号 / 右括号归入前一句；末尾没有标点的部分也算一句；
   只含空白的句子丢弃。按 token 的起始字符位置把 token 归到句子，截断后没有 token 的句子丢弃；
3. 每句的表示：
   - 语义表示：在句子的 token 区间内按整篇的同样方式计算（区间末 token 与区间均值），用的层和 f4 相同；
   - CNN 支路：在整篇上卷积一次，再在句子区间内做最大池化；
   - 文体特征：直接用整篇的值；
4. 用 f4 的同一个分类头给每句打分，整篇分数 = 各句 AI logit 的最大值；
5. 在 val 的 MIL 分数上重新拟合温度 + Platt（与训练时 calibrate() 同一实现），主结果取 0.5；
   另在 val 上取 Youden 阈值评一次（实验规范 §2.3）。

只在 val 上拟合；测试集每篇按同一规则切句、打分，不参与任何拟合（实验规范 §1）。
每篇另附一个整篇区间，得到的整篇 logit 与 eval 的 logit 应当一致（--check-preds 对照 eval 的逐条预测）。

用法::

    python -m ml.experiments.course_nlp.mil --checkpoint ml/checkpoints/text/course/f4a-qwen-fusion/best.pth \\
        --val-jsonl ml/datasets/text/data/detectrl/val.jsonl --evalset-dir ml/datasets/text/data/detectrl/evalsets \\
        --dump-preds ml/checkpoints/text/course/f4a-qwen-fusion/preds-mil \\
        --check-preds ml/checkpoints/text/course/f4a-qwen-fusion/preds

产出（默认在 checkpoint 同目录）：eval-report.mil.json（校准后 0.5）、eval-report.mil-youden.json（val Youden 阈值）、
run-meta.mil.json；--dump-preds 时逐条写出文本指纹、句数、得分最高的句子序号、整篇 logit 与 MIL logit，不含原文。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import os
import time

import numpy as np
import torch

from ml.common.run_meta import write_run_meta
from ml.experiments.course_nlp.report import build_report, dump_json, youden_threshold

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("mil")

TERMINATORS = frozenset("。！？；")
CLOSERS = frozenset("”’」』）】》〉)")      # 只收不会出现在句首的右侧符号，避免把下一句的开引号并进来
CHECK_WARN = 0.1                            # 整篇 logit 与 eval 预测相差超过它时告警（bf16 下批次组成不同会有微小差异）


# ---------------------------------------------------------------------------
# 切句与对齐
# ---------------------------------------------------------------------------

def split_sentences(text: str) -> list[tuple[int, int]]:
    """
    按 。！？； 切句
    @param text 原文
    @return 各句的字符区间 [起, 止)，按句序；只含空白的句子已丢弃
    """
    spans, start, i, n = [], 0, 0, len(text)
    while i < n:
        if text[i] in TERMINATORS:
            j = i + 1
            while j < n and (text[j] in TERMINATORS or text[j] in CLOSERS):
                j += 1
            spans.append((start, j))
            start = i = j
        else:
            i += 1
    if start < n:
        spans.append((start, n))
    return [(s, e) for s, e in spans if text[s:e].strip()]


def token_spans(offsets: list, sentences: list[tuple[int, int]], n_chars: int) -> list[tuple[int, int]]:
    """
    按 token 的起始字符位置把 token 归到句子，得到每句的 token 区间
    @param offsets 分词器的 offset_mapping，每个 token 的 (起, 止) 字符位置
    @param sentences split_sentences 的结果
    @param n_chars 原文字数
    @return 有 token 的句子的 token 区间 [起, 止)，按句序
    """
    owner = np.full(n_chars, -1, dtype=np.int64)
    for k, (s, e) in enumerate(sentences):
        owner[s:e] = k
    first: dict[int, int] = {}
    last: dict[int, int] = {}
    for t, (a, b) in enumerate(offsets):
        if a >= n_chars or (t > 0 and a == b == 0):      # 末尾特殊符号等没有对应字符的 token
            continue
        k = int(owner[a])
        if k < 0:
            continue
        first.setdefault(k, t)
        last[k] = t
    return [(first[k], last[k] + 1) for k in sorted(first)]


# ---------------------------------------------------------------------------
# 打分
# ---------------------------------------------------------------------------

def mil_scores(det, samples: list, device: torch.device, batch_size: int, tag: str) -> dict:
    """
    逐篇切句打分：一次前向得到各句 logit，整篇分数取最大值；另附整篇区间的 logit
    @param det load_detector_from_checkpoint 的结果（模型须有 span_logits，即 f4 系列）
    @param samples 样本
    @param device 设备
    @param batch_size 批大小
    @param tag 日志标签
    @return {mil, doc, n_sent, max_sent, labels, augment}，与 samples 同序
    """
    from ml.training.text.data import TextAIGCDataset, build_collate

    ds = TextAIGCDataset(samples, det.tokenizer, det.max_length, det.scaler, det.uses_surface, augment_prob=0.0)
    collate = build_collate(det.tokenizer.pad_token_id or 0)
    n = len(samples)
    mil, doc = np.zeros(n), np.zeros(n)
    n_sent, max_sent = np.zeros(n, dtype=np.int64), np.zeros(n, dtype=np.int64)
    order = sorted(range(n), key=lambda i: len(samples[i].text))      # 按长度分批，少填充
    det.model.eval()
    t0 = last_log = time.time()
    for b0 in range(0, n, batch_size):
        idx = order[b0: b0 + batch_size]
        items = [ds[i] for i in idx]
        spans_all = []
        for i, it in zip(idx, items):
            text = samples[i].text
            enc = det.tokenizer(text, max_length=det.max_length, truncation=True, padding=False,
                                return_offsets_mapping=True)
            if list(enc["input_ids"]) != list(it["input_ids"]):
                raise RuntimeError("切句用的分词结果与评测不一致，检查分词器参数")
            n_valid = len(it["input_ids"])
            sp = token_spans(enc["offset_mapping"], split_sentences(text), len(text)) or [(0, n_valid)]
            spans_all.append(sp + [(0, n_valid)])          # 最后一个区间是整篇
        batch = collate(items)
        ids = batch["input_ids"].to(device)
        mask = batch["attention_mask"].to(device)
        surf = batch["surface"].to(device) if det.uses_surface else None
        with torch.no_grad():
            outs = det.model.span_logits(ids, mask, surf, spans_all)
        for i, o in zip(idx, outs):
            o = o.float().cpu().numpy()
            sent = o[:-1]
            mil[i], doc[i] = float(sent.max()), float(o[-1])
            n_sent[i], max_sent[i] = len(sent), int(sent.argmax())
        now = time.time()
        if now - last_log >= 30 or b0 + batch_size >= n:
            done = min(b0 + batch_size, n)
            log.info("[%s] %d/%d（%.1f%%）elapsed=%.0fs", tag, done, n, 100.0 * done / max(n, 1), now - t0)
            last_log = now
    return {"mil": mil, "doc": doc, "n_sent": n_sent, "max_sent": max_sent,
            "labels": np.asarray([int(s.label) for s in samples]), "augment": [s.augment for s in samples]}


def dump_mil_preds(path: str, name: str, res: dict, samples: list, probs: np.ndarray, threshold: float) -> None:
    """
    逐条写出 MIL 预测；只写文本指纹（sha1 前 16 位，与 eval 的 preds 同口径），不写原文
    @param path 输出 jsonl 路径
    @param name 评测集名
    @param res mil_scores 的结果
    @param samples 与 res 同序的样本
    @param probs 校准后的 AI 概率
    @param threshold 判定阈值
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for i, s in enumerate(samples):
            f.write(json.dumps({
                "fp": hashlib.sha1(s.text.encode("utf-8")).hexdigest()[:16], "set": name, "label": int(s.label),
                "augment": s.augment, "source": s.source, "scenario": s.scenario, "chars": len(s.text),
                "n_sent": int(res["n_sent"][i]), "max_sent": int(res["max_sent"][i]),
                "doc_logit": round(float(res["doc"][i]), 6), "mil_logit": round(float(res["mil"][i]), 6),
                "prob": round(float(probs[i]), 6), "pred": int(probs[i] >= threshold),
            }, ensure_ascii=False) + "\n")


def check_against_preds(pred_dir: str, name: str, res: dict, samples: list) -> float | None:
    """
    把整篇区间的 logit 与 eval --dump-preds 的逐条 logit 对照（按文本指纹）
    @param pred_dir eval 的 preds 目录
    @param name 评测集名
    @param res mil_scores 的结果
    @param samples 与 res 同序的样本
    @return 最大绝对差；没有对应文件时为 None
    """
    path = os.path.join(pred_dir, f"{name}.jsonl")
    if not os.path.exists(path):
        log.warning("对照文件不存在，跳过：%s", path)
        return None
    ref: dict[str, list[float]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            ref.setdefault(r["fp"], []).append(float(r["logit"]))
    diffs = []
    for i, s in enumerate(samples):
        fp = hashlib.sha1(s.text.encode("utf-8")).hexdigest()[:16]
        if fp in ref:
            diffs.append(min(abs(res["doc"][i] - v) for v in ref[fp]))
    if not diffs:
        log.warning("[%s] 与 eval 的预测没有可对照的样本", name)
        return None
    worst = float(max(diffs))
    (log.warning if worst > CHECK_WARN else log.info)(
        "[%s] 整篇 logit 与 eval 预测对照 %d 条：最大差 %.5f%s", name, len(diffs), worst,
        "（超过告警线，检查模型加载与分词）" if worst > CHECK_WARN else "")
    return worst


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> None:
    """命令行入口"""
    ap = argparse.ArgumentParser(description="f5-mil 句级多示例打分（后处理，只作用于 f4 系列）")
    ap.add_argument("--checkpoint", required=True)
    ap.add_argument("--val-jsonl", default="ml/datasets/text/data/detectrl/val.jsonl")
    ap.add_argument("--evalset-dir", default="ml/datasets/text/data/detectrl/evalsets")
    ap.add_argument("--out-dir", default=None, help="报告目录，默认 checkpoint 同目录")
    ap.add_argument("--dump-preds", default=None, help="逐条预测输出目录（只含文本指纹）")
    ap.add_argument("--check-preds", default=None, help="eval --dump-preds 的目录，对照整篇 logit")
    ap.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    ap.add_argument("--batch-size", type=int, default=32)
    ap.add_argument("--temperature-max-iter", type=int, default=200)
    ap.add_argument("--platt-c", type=float, default=1.0)
    args = ap.parse_args()

    from ml.common.checkpoint import load_detector_from_checkpoint
    from ml.training.text.calibration import apply_calibration, calibrate
    from ml.training.text.data import load_jsonl

    t0 = time.time()
    device = torch.device(args.device)
    det = load_detector_from_checkpoint(args.checkpoint, device=device)
    if not hasattr(det.model, "span_logits"):
        raise SystemExit("f5-mil 只适用于大模型底座（f4 系列）的 checkpoint")
    out_dir = args.out_dir or (os.path.dirname(args.checkpoint) or ".")

    val = load_jsonl(args.val_jsonl, min_chars=0)
    r_val = mil_scores(det, val, device, args.batch_size, "val")
    params, p_val = calibrate(r_val["mil"], r_val["labels"], args.temperature_max_iter, args.platt_c)
    log.info("val 上的 MIL 校准：T=%.3f a=%.3f b=%.3f ECE %.4f→%.4f", params.temperature, params.platt_a,
             params.platt_b, params.ece_before, params.ece_after)

    files = sorted(glob.glob(os.path.join(args.evalset_dir, "eval_*.jsonl")))
    if not files:
        raise SystemExit(f"{args.evalset_dir} 下没有 eval_*.jsonl")
    sets, sent_stats, checks = {}, {}, {}
    for f in files:
        name = os.path.basename(f)[len("eval_"):-len(".jsonl")]
        samples = load_jsonl(f, min_chars=0)
        res = mil_scores(det, samples, device, args.batch_size, name)
        probs = apply_calibration(res["mil"], params)
        sets[name] = (probs, res["labels"], res["augment"])
        sent_stats[name] = {"n_sent_mean": round(float(res["n_sent"].mean()), 2),
                            "n_sent_max": int(res["n_sent"].max())}
        if args.dump_preds:
            dump_mil_preds(os.path.join(args.dump_preds, f"{name}.jsonl"), name, res, samples, probs, 0.5)
        if args.check_preds:
            checks[name] = check_against_preds(args.check_preds, name, res, samples)

    val_tuple = (p_val, r_val["labels"], r_val["augment"])
    version = f"{det.hparams.get('version') or 'course'}+mil"
    extra = {"method": "f5-mil", "checkpoint": args.checkpoint,
             "calibration": {k: float(v) for k, v in params.to_dict().items()},
             "sentence_split": "。！？；（连续标点与右引号 / 右括号并入前一句；末尾无标点部分算一句；空白句丢弃）",
             "doc_score": "各句 AI logit 的最大值", "sentences": sent_stats}
    if checks:
        extra["doc_logit_vs_eval_max_abs_diff"] = checks
    report = build_report(version, "mil_0_5", 0.5, val_tuple, sets, extra=extra)
    thr = youden_threshold(p_val, r_val["labels"])
    report_y = build_report(version, "mil_youden", thr, val_tuple, sets, extra=extra)
    dump_json(report, os.path.join(out_dir, "eval-report.mil.json"))
    dump_json(report_y, os.path.join(out_dir, "eval-report.mil-youden.json"))
    write_run_meta(out_dir, {"stage": "mil", "checkpoint": args.checkpoint,
                             "mil_time_sec": round(time.time() - t0, 1)}, filename="run-meta.mil.json")
    log.info("全部完成：%s | %s", out_dir, " ".join(f"{k}:F1={v['macro_f1']:.4f}/AUC={v['auroc']:.4f}"
                                                for k, v in report["sets"].items()))


if __name__ == "__main__":
    main()
