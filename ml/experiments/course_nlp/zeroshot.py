"""
零样本检测基线（z 系列）：Log-Likelihood / Log-Rank / Fast-DetectGPT / Binoculars
================================================================================

两个阶段：

1. score：用 observer / performer 两个因果语言模型给每条文本打原始分，写 scores/<split>.jsonl。
   一次前向同时算出 4 种分数；不训练任何参数。train 集也打分，供第二阶段把零样本分数作为融合模型特征。
2. eval：只在 val 上为每种方法取 Youden 阈值（实验规范 §2.3），再到 6 套评测集上算 Macro-F1 / AUROC 等，
   每种方法写 <out>/<编号>/eval-report.json。

用法::

    python -m ml.experiments.course_nlp.zeroshot score --data-dir ml/datasets/text/data/detectrl \\
        --out ml/checkpoints/text/course/zeroshot --splits val,evalsets,train
    python -m ml.experiments.course_nlp.zeroshot eval --out ml/checkpoints/text/course/zeroshot

分数定义（t 为目标 token，p_o / p_p 为 observer / performer 的下一词分布，均对有效位置取平均或求和）：
    loglik         mean_t log p_o(x_t)                                     越大越像 AI
    logrank        mean_t log rank_o(x_t)                                  越小越像 AI
    fastdetectgpt  (Σ log p_o(x_t) − Σ μ_t) / sqrt(Σ σ²_t)，μ/σ² 为 p_o 下 log p_o 的解析均值 / 方差
                   （Bao et al., 2024 解析式；sampling 与 scoring 模型都取 observer，即白盒设定）  越大越像 AI
    binoculars     logPPL_p(x) / X-PPL，X-PPL = mean_t [ −Σ_v p_o(v) log p_p(v) ]
                   （Hans et al., 2024 官方实现口径）                         越小越像 AI
scores 文件保存原始值；eval 阶段按 METHODS 中的方向统一成"越大越像 AI"。
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import math
import os
import time

import numpy as np
import torch

from ml.common.run_meta import write_run_meta
from ml.datasets.text.schema import iter_jsonl
from ml.training.text.calibration import auroc, binary_metrics, roc_curve, tpr_at_fpr

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("zeroshot")

# 编号 → (scores 字段, 方向)；方向 −1 表示原始值越小越像 AI
METHODS: dict[str, tuple[str, int]] = {
    "z1-loglik": ("loglik", 1),
    "z2-logrank": ("logrank", -1),
    "z3-fastdetectgpt": ("fastdetectgpt", 1),
    "z4-binoculars": ("binoculars", -1),
}
SCORE_FIELDS = tuple(f for f, _ in METHODS.values())
DEFAULT_OBSERVER = "Qwen/Qwen2.5-1.5B"
DEFAULT_PERFORMER = "Qwen/Qwen2.5-1.5B-Instruct"


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

def text_key(text: str) -> str:
    """
    文本指纹，用于把 scores 与训练 / 评测样本对齐（val / train 没有稳定 id）
    @param text 样本原文
    @return sha1 前 16 位
    """
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def resolve_splits(data_dir: str, splits: list[str]) -> dict[str, str]:
    """
    把 split 名展开成 {输出名: jsonl 路径}
    @param data_dir ingest_detectrl.py 的输出目录
    @param splits 可含 train / val / evalsets（展开为全部 eval_*.jsonl）/ 具体评测集名如 eval_normal
    @return 有序字典，键为 scores 文件名（不含扩展名）
    """
    out: dict[str, str] = {}
    for sp in splits:
        if sp == "evalsets":
            for f in sorted(glob.glob(os.path.join(data_dir, "evalsets", "eval_*.jsonl"))):
                out[os.path.basename(f)[:-len(".jsonl")]] = f
        elif sp.startswith("eval_"):
            out[sp] = os.path.join(data_dir, "evalsets", f"{sp}.jsonl")
        else:
            out[sp] = os.path.join(data_dir, f"{sp}.jsonl")
    missing = [p for p in out.values() if not os.path.exists(p)]
    if missing:
        raise SystemExit(f"找不到数据文件：{missing}，先执行 course_nlp.sh data")
    return out


# ---------------------------------------------------------------------------
# 打分
# ---------------------------------------------------------------------------

def load_lm(name: str, device: torch.device, dtype: torch.dtype):
    """
    加载因果语言模型（推理模式）
    @param name HF 模型名或本地路径
    @param device 设备
    @param dtype 权重精度
    @return eval 模式的模型
    """
    from transformers import AutoModelForCausalLM
    # Qwen2.5 已被 transformers 原生支持，不开 trust_remote_code，避免执行模型仓库里的远程代码
    model = AutoModelForCausalLM.from_pretrained(name, torch_dtype=dtype)
    return model.to(device).eval()


@torch.no_grad()
def token_scores(lo: torch.Tensor, lp: torch.Tensor, tgt: torch.Tensor) -> dict[str, float]:
    """
    计算单条文本的 4 种零样本分数
    @param lo observer 在有效位置上的 logits，形状 (n, V)，已对齐为"预测 tgt"
    @param lp performer 在同样位置上的 logits，形状 (n, V)
    @param tgt 目标 token id，形状 (n,)
    @return {loglik, logrank, fastdetectgpt, binoculars}；n=0 时全为 NaN
    """
    if tgt.numel() == 0:
        return {k: float("nan") for k in SCORE_FIELDS}
    lo, lp = lo.float(), lp.float()
    lso = torch.log_softmax(lo, dim=-1)
    lsp = torch.log_softmax(lp, dim=-1)
    ll_tok = lso.gather(-1, tgt[:, None]).squeeze(-1)                       # log p_o(x_t)
    rank = (lo > lo.gather(-1, tgt[:, None])).sum(-1).float() + 1.0         # 1 为最可能
    po = lso.exp()
    mu = (po * lso).sum(-1)                                                 # E_{p_o}[log p_o]
    var = ((po * lso.square()).sum(-1) - mu.square()).clamp_min(0.0)
    fdg = (ll_tok.sum() - mu.sum()) / var.sum().clamp_min(1e-12).sqrt()
    log_ppl = -lsp.gather(-1, tgt[:, None]).squeeze(-1).mean()              # performer 的 log PPL
    x_ppl = -(po * lsp).sum(-1).mean()                                      # observer 分布下 performer 的交叉熵
    return {
        "loglik": float(ll_tok.mean()),
        "logrank": float(rank.log().mean()),
        "fastdetectgpt": float(fdg),
        "binoculars": float(log_ppl / x_ppl.clamp_min(1e-12)),
    }


@torch.no_grad()
def score_texts(texts: list[str], tok, observer, performer, device: torch.device,
                max_length: int, batch_size: int) -> list[dict]:
    """
    批量打分；按 token 长度排序分批以减少 padding，结果按输入顺序返回
    @param texts 文本列表
    @param tok 共享分词器（observer 与 performer 须同词表）
    @param observer observer 模型
    @param performer performer 模型
    @param device 设备
    @param max_length 截断长度（token），与微调模型一致
    @param batch_size 批大小
    @return 与 texts 同序的分数字典列表，额外含 n_tokens
    """
    lengths = [len(tok(t, truncation=True, max_length=max_length)["input_ids"]) for t in texts]
    order = np.argsort(lengths)[::-1]          # 长的先跑，显存不够会尽早暴露
    out: list[dict | None] = [None] * len(texts)
    t0 = time.time()
    for bi in range(0, len(order), batch_size):
        idx = order[bi:bi + batch_size]
        enc = tok([texts[i] for i in idx], truncation=True, max_length=max_length, padding=True,
                  return_tensors="pt").to(device)
        lo_all = observer(**enc).logits[:, :-1]
        lp_all = performer(**enc).logits[:, :-1]
        if lo_all.shape[-1] != lp_all.shape[-1]:
            raise SystemExit(f"observer / performer 词表大小不同：{lo_all.shape[-1]} vs {lp_all.shape[-1]}")
        tgt_all = enc["input_ids"][:, 1:]
        valid_all = enc["attention_mask"][:, 1:].bool()
        for j, i in enumerate(idx):
            v = valid_all[j]
            s = token_scores(lo_all[j][v], lp_all[j][v], tgt_all[j][v])
            s["n_tokens"] = int(enc["attention_mask"][j].sum())
            out[i] = s
        done = bi + len(idx)
        if (bi // batch_size) % 50 == 0 or done == len(order):
            log.info("  %d/%d  %.1f 条/秒", done, len(order), done / max(time.time() - t0, 1e-6))
    return out  # type: ignore[return-value]


def cmd_score(args: argparse.Namespace) -> None:
    """
    score 阶段：逐 split 打分并写 scores/<split>.jsonl；已完整存在的文件跳过（可续跑）
    @param args 命令行参数
    """
    from transformers import AutoTokenizer
    device = torch.device(args.device)
    dtype = torch.bfloat16 if device.type == "cuda" else torch.float32
    splits = resolve_splits(args.data_dir, [s.strip() for s in args.splits.split(",") if s.strip()])
    score_dir = os.path.join(args.out, "scores")
    os.makedirs(score_dir, exist_ok=True)

    tok = AutoTokenizer.from_pretrained(args.observer)
    tok.padding_side = "right"
    if tok.pad_token is None:
        tok.pad_token = tok.eos_token
    observer = load_lm(args.observer, device, dtype)
    performer = observer if args.performer == args.observer else load_lm(args.performer, device, dtype)
    log.info("observer=%s performer=%s device=%s dtype=%s max_length=%d batch=%d",
             args.observer, args.performer, device, dtype, args.max_length, args.batch_size)

    t_all = time.time()
    counts: dict[str, int] = {}
    for name, path in splits.items():
        samples = list(iter_jsonl(path))
        if args.max_samples:
            samples = samples[:args.max_samples]
        dst = os.path.join(score_dir, f"{name}.jsonl")
        if os.path.exists(dst) and sum(1 for _ in open(dst, encoding="utf-8")) == len(samples):
            log.info("[%s] 已存在且条数一致，跳过：%s", name, dst)
            counts[name] = len(samples)
            continue
        log.info("[%s] %d 条 ← %s", name, len(samples), path)
        scores = score_texts([s.text for s in samples], tok, observer, performer, device,
                             args.max_length, args.batch_size)
        tmp = dst + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            for i, (s, sc) in enumerate(zip(samples, scores)):
                row = {"idx": i, "key": text_key(s.text), "label": s.label, "augment": s.augment,
                       "scenario": s.scenario, "source": s.source, **sc}
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        os.replace(tmp, dst)       # 写完再改名，中断不会留下半截文件被误判为完成
        counts[name] = len(samples)
        n_nan = sum(1 for sc in scores if any(math.isnan(sc[k]) for k in SCORE_FIELDS))
        if n_nan:
            log.warning("[%s] %d 条文本有效 token 不足，分数为 NaN（eval 阶段按 val 中位数填充）", name, n_nan)

    write_run_meta(args.out, {"stage": "zeroshot-score", "observer": args.observer, "performer": args.performer,
                              "max_length": args.max_length, "batch_size": args.batch_size, "dtype": str(dtype),
                              "splits": counts, "score_time_sec": round(time.time() - t_all, 1)},
                   filename="run-meta.score.json")


# ---------------------------------------------------------------------------
# 评测
# ---------------------------------------------------------------------------

def read_scores(path: str) -> list[dict]:
    """
    读取 scores 文件
    @param path scores/<split>.jsonl
    @return 行字典列表
    """
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def oriented(rows: list[dict], field: str, sign: int, fill: float) -> np.ndarray:
    """
    取出某方法分数并统一为"越大越像 AI"
    @param rows scores 行
    @param field 分数字段
    @param sign 方向（1 / −1）
    @param fill NaN 的填充值（原始尺度，取 val 中位数）
    @return 一维分数数组
    """
    raw = np.asarray([r[field] for r in rows], dtype=np.float64)
    raw = np.where(np.isnan(raw), fill, raw)
    return sign * raw


def youden_threshold(scores: np.ndarray, labels: np.ndarray) -> float:
    """
    Youden 阈值（TPR − FPR 最大处）；分数无界，不做 [0,1] 截断
    @param scores 越大越像 AI 的分数
    @param labels 0/1 标签
    @return 判 AI 的阈值（score >= 阈值 判 AI）
    """
    fpr, tpr, thr = roc_curve(scores, labels)
    j = int(np.argmax(tpr - fpr))
    if not np.isfinite(thr[j]):    # 最优点落在"全判人类"端：阈值取最大分数之上
        return float(np.max(scores) + 1e-6)
    return float(thr[j])


def set_metrics(s: np.ndarray, y: np.ndarray, threshold: float, rows: list[dict]) -> dict:
    """
    单个评测集的指标，含按 augment 分组（attack 集看三种攻击各自的影响）
    @param s 统一方向后的分数
    @param y 标签
    @param threshold val 上确定的阈值
    @param rows scores 行（取 augment 分组）
    @return 指标字典，字段与 eval.py 的 eval-report 对齐
    """
    m = binary_metrics(s, y, threshold)
    m.update({"n": int(len(y)), "n_ai": int(y.sum()), "n_human": int(len(y) - y.sum()),
              "auroc": auroc(s, y), "threshold": threshold})
    for t in (0.01, 0.05):
        m[f"tpr_at_fpr_{int(t * 100)}pct"] = tpr_at_fpr(s, y, t)[0]
    m["by_augment"] = {}
    for aug in sorted({r["augment"] for r in rows}):
        idx = np.asarray([i for i, r in enumerate(rows) if r["augment"] == aug])
        gm = binary_metrics(s[idx], y[idx], threshold)
        gm["n"] = int(len(idx))
        if y[idx].min() != y[idx].max():
            gm["auroc"] = auroc(s[idx], y[idx])
        m["by_augment"][aug] = gm
    return m


def cmd_eval(args: argparse.Namespace) -> None:
    """
    eval 阶段：val 定阈值 → 6 套评测集出指标，每种方法一个 eval-report.json
    @param args 命令行参数
    """
    score_dir = os.path.join(args.out, "scores")
    val_path = os.path.join(score_dir, "val.jsonl")
    if not os.path.exists(val_path):
        raise SystemExit(f"缺少 {val_path}：先跑 score 阶段（splits 含 val）")
    val_rows = read_scores(val_path)
    y_val = np.asarray([r["label"] for r in val_rows])
    eval_files = sorted(glob.glob(os.path.join(score_dir, "eval_*.jsonl")))
    if not eval_files:
        raise SystemExit("没有评测集分数：score 阶段 splits 需含 evalsets")
    evals = {os.path.basename(f)[len("eval_"):-len(".jsonl")]: read_scores(f) for f in eval_files}

    meta_path = os.path.join(args.out, "run-meta.score.json")
    score_meta = json.load(open(meta_path, encoding="utf-8")) if os.path.exists(meta_path) else {}
    for code, (field, sign) in METHODS.items():
        raw_val = np.asarray([r[field] for r in val_rows], dtype=np.float64)
        fill = float(np.nanmedian(raw_val))
        s_val = oriented(val_rows, field, sign, fill)
        thr = youden_threshold(s_val, y_val)
        report = {
            "version": f"course-{code}", "method": field, "direction": "score 越大越像 AI（原始值乘以 %d）" % sign,
            "observer": score_meta.get("observer"), "performer": score_meta.get("performer"),
            "threshold_key": "youden_val", "threshold": thr, "nan_fill_raw": fill,
            "val": set_metrics(s_val, y_val, thr, val_rows), "sets": {},
        }
        for name, rows in evals.items():
            y = np.asarray([r["label"] for r in rows])
            report["sets"][name] = set_metrics(oriented(rows, field, sign, fill), y, thr, rows)
        dst_dir = os.path.join(args.out, code)
        os.makedirs(dst_dir, exist_ok=True)
        with open(os.path.join(dst_dir, "eval-report.json"), "w", encoding="utf-8", newline="\n") as f:
            json.dump(report, f, ensure_ascii=False, indent=2, default=float)
        log.info("%-18s thr=%.4f val_macro_f1=%.4f | %s", code, thr, report["val"]["macro_f1"],
                 " ".join(f"{k}:F1={v['macro_f1']:.4f}/AUC={v['auroc']:.4f}" for k, v in report["sets"].items()))
    write_run_meta(args.out, {"stage": "zeroshot-eval", "methods": list(METHODS)}, filename="run-meta.eval.json")


def main() -> None:
    """命令行入口：score / eval 两个子命令"""
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    sub = p.add_subparsers(dest="cmd", required=True)
    ps = sub.add_parser("score", help="给各 split 打零样本原始分")
    ps.add_argument("--data-dir", default="ml/datasets/text/data/detectrl")
    ps.add_argument("--out", default="ml/checkpoints/text/course/zeroshot")
    ps.add_argument("--splits", default="val,evalsets,train", help="逗号分隔：train / val / evalsets / eval_xxx")
    ps.add_argument("--observer", default=DEFAULT_OBSERVER)
    ps.add_argument("--performer", default=DEFAULT_PERFORMER)
    ps.add_argument("--max-length", type=int, default=512, help="token 截断长度，与微调模型一致")
    ps.add_argument("--batch-size", type=int, default=8)
    ps.add_argument("--max-samples", type=int, default=None, help="冒烟用：每个 split 只取前 N 条")
    ps.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    pe = sub.add_parser("eval", help="val 定阈值，评测集出指标")
    pe.add_argument("--out", default="ml/checkpoints/text/course/zeroshot")
    args = p.parse_args()
    if args.cmd == "score":
        cmd_score(args)
    else:
        cmd_eval(args)


if __name__ == "__main__":
    main()
