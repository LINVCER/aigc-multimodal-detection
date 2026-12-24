"""
f4b 选层：冻结底座 + 训练集加噪验证（实验规范 §3.2）；以及首跑前的 token 长度统计（§5.4）
=====================================================================================

select（只用训练集，不看 val，也不看测试集）：
1. 按训练时同样的方式采样训练集（1:1，data.sample_seed），再按 seed 42 抽人写、AI 各 2,000 条；
2. 把抽出的 AI 文本按 5% 的汉字比例随机换字，得到加噪副本。替换字从 GB2312 一级字（3,755 个常用字）均匀抽，
   和测试集的混写 / 回译 / 形近字三种攻击都不是同一类；
3. 冻结底座（量化方式与配置相同，不挂 LoRA）前向一次，取第 1..N 个 decoder 层的输出在有效 token 上的均值。
   层号约定与 ml/common/llm_fusion_model.py 相同：第 L 层指第 L 个 decoder 层的输出，不含嵌入层；
4. 每层做一次分层 5 折交叉验证：标准化 + 逻辑回归（C=0.5）只在训练折的干净文本上拟合；验证折里人写文本用原文、
   AI 文本用加噪副本打分；5 折的验证分数合起来算一个 AUROC。同时报干净验证的 AUROC 作参照；
5. 加噪 AUROC 最高的层记为 L*（并列取较浅的层），窗口 [L*-2, L*+2] 截到 [1, N]。

lenstats（首跑前定最大长度）：按同样方式采样训练集，统计底座分词后的 token 数分布和各截断长度下被截断的比例。
不需要显卡。

用法::

    python -m ml.experiments.course_nlp.layersel select --config ml/configs/text/course/course-f4b-qwen-mid.yaml \\
        --out ml/checkpoints/text/course/layersel
    python -m ml.experiments.course_nlp.layersel lenstats --config ml/configs/text/course/course-f4a-qwen-fusion.yaml \\
        --out ml/checkpoints/text/course/layersel

产出：layersel.json / lenstats.json 与对应的 run-meta.*.json；select 结束时打印要写进 f4b / f4c 配置的 pool_layers。
"""
from __future__ import annotations

import argparse
import logging
import os
import random
import time
import warnings

import numpy as np
import torch
import yaml

from ml.common.run_meta import write_run_meta
from ml.experiments.course_nlp.report import dump_json

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("layersel")

PER_CLASS = 2000          # 人写、AI 各抽这么多条
NOISE_RATE = 0.05         # 加噪：汉字替换比例
SELECT_SEED = 42          # 抽样与加噪的种子
FOLDS = 5
PROBE_C = 0.5
WINDOW_HALF = 2           # 窗口 [L*-2, L*+2]
LENGTH_CUTS = (256, 384, 512)
GB2312_LEVEL1 = 3755


# ---------------------------------------------------------------------------
# 数据
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    """
    读训练配置
    @param path yaml 路径
    @return 配置字典
    """
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def sample_train(cfg: dict) -> list:
    """
    与 train.py 完全相同的训练集采样（读入 → augment_mix → 场景均衡 1:1），保证选层看到的就是训练用的样本
    @param cfg 训练配置
    @return 采样后的训练样本
    """
    from ml.training.text.data import augment_mix_sampler, load_jsonl, scenario_balanced_sampler

    dcfg, tcfg = cfg["data"], cfg["train"]
    sample_seed = int(dcfg.get("sample_seed", int(tcfg.get("seed", 42))))
    raw = load_jsonl(dcfg["train_jsonl"], min_chars=int(dcfg.get("min_chars", 120)))
    if dcfg.get("augment_mix"):
        raw = augment_mix_sampler(raw, dcfg["augment_mix"], seed=sample_seed)
    return scenario_balanced_sampler(raw, dcfg.get("scenario_mix", {}), total=dcfg.get("train_total"), seed=sample_seed)


def gb2312_level1_chars() -> list[str]:
    """
    GB2312 一级汉字（16–55 区，3,755 个常用字），作为随机换字的字池
    @return 字列表
    """
    chars = []
    for hi in range(0xB0, 0xD8):
        for lo in range(0xA1, 0xFF):
            try:
                chars.append(bytes([hi, lo]).decode("gb2312"))
            except UnicodeDecodeError:     # 55 区末尾 5 个码位未定义
                continue
    if len(chars) != GB2312_LEVEL1:
        raise RuntimeError(f"GB2312 一级字应为 {GB2312_LEVEL1} 个，得到 {len(chars)}")
    return chars


def is_cjk(ch: str) -> bool:
    """
    是否为基本区汉字
    @param ch 单个字符
    @return 是否汉字
    """
    return "\u4e00" <= ch <= "\u9fff"


def add_char_noise(text: str, rate: float, pool: list[str], rng: random.Random) -> tuple[str, int]:
    """
    随机换字：在汉字位置中不放回地抽 round(汉字数 × rate) 个（至少 1 个），各换成字池里另一个字
    @param text 原文
    @param rate 替换比例
    @param pool 替换字池
    @param rng 随机数发生器
    @return (加噪文本, 实际替换的字数)
    """
    idx = [i for i, ch in enumerate(text) if is_cjk(ch)]
    if not idx:
        return text, 0
    k = min(len(idx), max(1, int(round(len(idx) * rate))))
    chars = list(text)
    for i in rng.sample(idx, k):
        new = chars[i]
        while new == chars[i]:
            new = pool[rng.randrange(len(pool))]
        chars[i] = new
    return "".join(chars), k


# ---------------------------------------------------------------------------
# 特征
# ---------------------------------------------------------------------------

def layer_means(model: torch.nn.Module, tokenizer, texts: list[str], max_length: int, batch_size: int,
                device: torch.device) -> np.ndarray:
    """
    每条文本在各 decoder 层输出上的有效 token 均值（右侧填充，按长度分批以减少填充）
    @param model 冻结的底座
    @param tokenizer 底座的分词器（与训练时同样的截断方式）
    @param texts 文本
    @param max_length 最大 token 数
    @param batch_size 批大小
    @param device 设备
    @return [层数, 文本数, H] float32
    """
    from ml.common.llm_fusion_model import _first_tensor, decoder_layers

    layers = decoder_layers(model)
    feats = np.zeros((len(layers), len(texts), model.config.hidden_size), dtype=np.float32)
    state: dict = {"mask": None, "buf": {}}

    def make_hook(li: int):
        """
        生成第 li 层（0 起）的钩子：直接在钩子里做有效 token 均值，不保留整段隐状态
        @param li 层下标
        @return 钩子函数
        """
        def hook(_module, _inputs, output):
            """记录该层的有效 token 均值"""
            hs = _first_tensor(output).float()
            m = state["mask"]
            state["buf"][li] = ((hs * m).sum(1) / m.sum(1).clamp_min(1.0)).cpu().numpy()
        return hook

    handles = [layer.register_forward_hook(make_hook(i)) for i, layer in enumerate(layers)]
    enc = tokenizer(texts, max_length=max_length, truncation=True, padding=False)["input_ids"]
    order = sorted(range(len(texts)), key=lambda i: len(enc[i]))
    pad_id = tokenizer.pad_token_id if tokenizer.pad_token_id is not None else 0
    t0 = last = time.time()
    try:
        with torch.no_grad():
            for b0 in range(0, len(order), batch_size):
                idx = order[b0: b0 + batch_size]
                width = max(len(enc[i]) for i in idx)
                ids = torch.full((len(idx), width), pad_id, dtype=torch.long)
                mask = torch.zeros((len(idx), width), dtype=torch.long)
                for r, i in enumerate(idx):
                    ids[r, : len(enc[i])] = torch.as_tensor(enc[i])
                    mask[r, : len(enc[i])] = 1
                ids, mask = ids.to(device), mask.to(device)
                state["mask"] = mask.unsqueeze(-1).float()
                state["buf"] = {}
                model(input_ids=ids, attention_mask=mask)
                if len(state["buf"]) != len(layers):
                    raise RuntimeError(f"只取到 {len(state['buf'])}/{len(layers)} 层的输出")
                for li in range(len(layers)):
                    feats[li, idx] = state["buf"][li]
                now = time.time()
                if now - last >= 30 or b0 + batch_size >= len(order):
                    log.info("特征 %d/%d（%.1f%%）elapsed=%.0fs", min(b0 + batch_size, len(order)), len(order),
                             100.0 * min(b0 + batch_size, len(order)) / len(order), now - t0)
                    last = now
    finally:
        for h in handles:
            h.remove()
    if not np.isfinite(feats).all():
        raise RuntimeError("层特征里有 NaN / Inf")
    return feats


def probe_auroc(x_clean: np.ndarray, x_noisy_ai: np.ndarray, labels: np.ndarray, ai_row: np.ndarray,
                folds: int = FOLDS, c: float = PROBE_C, seed: int = SELECT_SEED) -> tuple[float, float]:
    """
    单层探针的分层 K 折交叉验证：只在训练折的干净文本上拟合，验证折人写用原文、AI 用加噪副本
    @param x_clean [n, H] 干净文本特征
    @param x_noisy_ai [n_ai, H] AI 文本加噪副本的特征
    @param labels [n] 0 人写 / 1 AI
    @param ai_row [n] 每条 AI 文本在 x_noisy_ai 中的行号（人写为 -1）
    @param folds 折数
    @param c 逻辑回归的正则强度倒数
    @param seed 分折种子
    @return (加噪验证 AUROC, 干净验证 AUROC)
    """
    from sklearn.exceptions import ConvergenceWarning
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    from ml.training.text.calibration import auroc

    s_noise = np.zeros(len(labels))
    s_clean = np.zeros(len(labels))
    skf = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed)
    for tr, va in skf.split(x_clean, labels):
        probe = make_pipeline(StandardScaler(), LogisticRegression(C=c, max_iter=2000))
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ConvergenceWarning)
            probe.fit(x_clean[tr], labels[tr])
        s_clean[va] = probe.decision_function(x_clean[va])
        xv = x_clean[va].copy()
        is_ai = labels[va] == 1
        xv[is_ai] = x_noisy_ai[ai_row[va][is_ai]]
        s_noise[va] = probe.decision_function(xv)
    return float(auroc(s_noise, labels)), float(auroc(s_clean, labels))


def pick_window(auroc_noise: list[float], half: int = WINDOW_HALF) -> tuple[int, list[int]]:
    """
    取加噪 AUROC 最高的层（并列取较浅的层）及其窗口
    @param auroc_noise 第 1..N 层的加噪 AUROC
    @param half 窗口半宽
    @return (L*, [起, 止])，层号 1 起，窗口截到 [1, N]
    """
    best = int(np.argmax(np.asarray(auroc_noise))) + 1
    return best, [max(1, best - half), min(len(auroc_noise), best + half)]


# ---------------------------------------------------------------------------
# 子命令
# ---------------------------------------------------------------------------

def cmd_select(args: argparse.Namespace) -> None:
    """
    选层主流程
    @param args 命令行参数
    """
    from transformers import AutoTokenizer

    from ml.common.llm_fusion_model import load_llm_backbone, resolve_llm_config

    t0 = time.time()
    cfg = load_config(args.config)
    mcfg = cfg["model"]
    if not mcfg.get("llm"):
        raise SystemExit(f"{args.config} 不是大模型底座配置（缺 model.llm）")
    llm = dict(mcfg["llm"])
    llm["pool"], llm["pool_layers"] = "last", None          # 选层只用底座本身，与配置里的窗口无关
    llm = resolve_llm_config(llm)
    max_length = int(args.max_length or cfg["data"].get("max_length", 512))
    device = torch.device(args.device)
    local_only = bool(mcfg.get("local_files_only")) or os.path.isdir(mcfg["backbone"])

    train = sample_train(cfg)
    rng = random.Random(SELECT_SEED)
    human = [s for s in train if int(s.label) == 0]
    ai = [s for s in train if int(s.label) == 1]
    n = min(args.per_class, len(human), len(ai))
    if n < args.per_class:
        log.warning("训练集不足：每类只抽到 %d 条（要求 %d）", n, args.per_class)
    human, ai = rng.sample(human, n), rng.sample(ai, n)
    pool = gb2312_level1_chars()
    noisy, n_sub = [], []
    for s in ai:
        t, k = add_char_noise(s.text, NOISE_RATE, pool, rng)
        noisy.append(t)
        n_sub.append(k)
    log.info("样本：人写 %d、AI %d；加噪平均每条换 %.1f 字", n, n, float(np.mean(n_sub)) if n_sub else 0.0)

    log.info("加载底座 %s（quantize=%s，不挂 LoRA）", mcfg["backbone"], llm["quantize"])
    tokenizer = AutoTokenizer.from_pretrained(mcfg["backbone"], trust_remote_code=True, local_files_only=local_only)
    model = load_llm_backbone(mcfg["backbone"], llm["quantize"], None, local_only, device)
    if llm["quantize"] != "nf4":
        model.to(device)
    model.eval()
    for p in model.parameters():
        p.requires_grad = False

    texts = [s.text for s in human] + [s.text for s in ai]
    labels = np.asarray([0] * n + [1] * n)
    ai_row = np.asarray([-1] * n + list(range(n)))
    x_clean = layer_means(model, tokenizer, texts, max_length, args.batch_size, device)
    x_noisy = layer_means(model, tokenizer, noisy, max_length, args.batch_size, device)
    n_layers = x_clean.shape[0]
    del model
    if device.type == "cuda":
        torch.cuda.empty_cache()

    rows = []
    for li in range(n_layers):
        a_noise, a_clean = probe_auroc(x_clean[li].astype(np.float64), x_noisy[li].astype(np.float64), labels, ai_row)
        rows.append({"layer": li + 1, "auroc_noise": round(a_noise, 6), "auroc_clean": round(a_clean, 6)})
        log.info("L%-3d 加噪 AUROC=%.4f  干净 AUROC=%.4f", li + 1, a_noise, a_clean)
    best, window = pick_window([r["auroc_noise"] for r in rows])

    result = {
        "stage": "layersel", "config": args.config, "backbone": mcfg["backbone"], "quantize": llm["quantize"],
        "max_length": max_length, "num_layers": n_layers, "per_class": n, "select_seed": SELECT_SEED,
        "noise_rate": NOISE_RATE, "char_pool": f"GB2312 一级汉字 {GB2312_LEVEL1} 个",
        "noised_chars_mean": round(float(np.mean(n_sub)), 3) if n_sub else 0.0,
        "probe": f"StandardScaler + LogisticRegression(C={PROBE_C}, max_iter=2000)，分层 {FOLDS} 折",
        "feature": "各 decoder 层输出在有效 token 上的均值（层号 1 起，不含嵌入层）",
        "layers": rows, "best_layer": best, "pool_layers": window,
    }
    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(args.out, "layersel.json")
    dump_json(result, out)
    write_run_meta(args.out, {"stage": "layersel", "config": args.config, "best_layer": best, "pool_layers": window,
                              "layersel_time_sec": round(time.time() - t0, 1)}, filename="run-meta.layersel.json")
    log.info("L*=%d（加噪 AUROC=%.4f），窗口 %s → %s", best, rows[best - 1]["auroc_noise"], window, out)
    print(f"\n把下面这行写进 course-f4b-qwen-mid.yaml 与 course-f4c-qwen-mid-cls.yaml 的 model.llm，提交后冻结：\n"
          f"    pool_layers: [{window[0]}, {window[1]}]")


def _percentiles(values: list[int]) -> dict:
    """
    长度分布的常用分位数
    @param values 长度列表
    @return {p50, p75, p90, p95, p99, max, mean}
    """
    v = np.asarray(values, dtype=np.float64)
    out = {f"p{q}": float(np.percentile(v, q)) for q in (50, 75, 90, 95, 99)}
    out.update({"max": float(v.max()), "mean": round(float(v.mean()), 1)})
    return out


def cmd_lenstats(args: argparse.Namespace) -> None:
    """
    训练集的 token 长度分布（首跑前定 f4 的最大长度，实验规范 §5.4）
    @param args 命令行参数
    """
    from transformers import AutoTokenizer

    t0 = time.time()
    cfg = load_config(args.config)
    backbone = cfg["model"]["backbone"]
    local_only = bool(cfg["model"].get("local_files_only")) or os.path.isdir(backbone)
    tokenizer = AutoTokenizer.from_pretrained(backbone, trust_remote_code=True, local_files_only=local_only)
    train = sample_train(cfg)
    lens: list[int] = []
    for b0 in range(0, len(train), 512):
        enc = tokenizer([s.text for s in train[b0: b0 + 512]], truncation=False, padding=False)["input_ids"]
        lens.extend(len(x) for x in enc)
    chars = [len(s.text) for s in train]
    arr = np.asarray(lens)
    by_label = {}
    for lab, name in ((0, "human"), (1, "ai")):
        sel = [ln for ln, s in zip(lens, train) if int(s.label) == lab]
        if sel:
            by_label[name] = _percentiles(sel)
    stats = {
        "stage": "lenstats", "config": args.config, "backbone": backbone, "n": len(train),
        "tokens": _percentiles(lens), "tokens_by_label": by_label, "chars": _percentiles(chars),
        "chars_per_token": round(float(np.sum(chars)) / max(float(arr.sum()), 1.0), 3),
        "truncated_frac": {str(c): round(float((arr > c).mean()), 4) for c in LENGTH_CUTS},
        # 动态填充下的计算量近似正比于实际 token 数：改 384 能少算多少
        "tokens_saved_384_vs_512": round(1.0 - float(np.minimum(arr, 384).sum()) / max(float(np.minimum(arr, 512).sum()), 1.0), 4),
    }
    p95 = stats["tokens"]["p95"]
    stats["suggestion"] = ("p95 ≤ 384：可以改成 384（被截断的样本不超过 5%），但必须在任何 f4 实验运行前写进 f4a/b/c 配置"
                           if p95 <= 384 else "p95 > 384：保持 512")
    os.makedirs(args.out, exist_ok=True)
    out = os.path.join(args.out, "lenstats.json")
    dump_json(stats, out)
    write_run_meta(args.out, {"stage": "lenstats", "config": args.config,
                              "lenstats_time_sec": round(time.time() - t0, 1)}, filename="run-meta.lenstats.json")
    log.info("训练集 %d 条：token p50=%.0f p90=%.0f p95=%.0f p99=%.0f max=%.0f；字/token=%.2f",
             len(train), stats["tokens"]["p50"], stats["tokens"]["p90"], p95, stats["tokens"]["p99"],
             stats["tokens"]["max"], stats["chars_per_token"])
    log.info("超过 256 / 384 / 512 token 的比例：%s；改 384 少算 token %.1f%%", stats["truncated_frac"],
             100 * stats["tokens_saved_384_vs_512"])
    print(f"\n建议：{stats['suggestion']}（详见 {out}）")


def main() -> None:
    """命令行入口"""
    ap = argparse.ArgumentParser(description="f4b 选层（训练集加噪验证）与 token 长度统计")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("select", help="选层：冻结底座 + 训练集加噪验证")
    sp.add_argument("--config", required=True, help="f4b 配置（取底座、量化方式、数据与最大长度）")
    sp.add_argument("--out", required=True, help="输出目录")
    sp.add_argument("--per-class", type=int, default=PER_CLASS, help="人写、AI 各抽多少条（规范为 2000，只为本地自测而开放）")
    sp.add_argument("--max-length", type=int, default=None, help="默认取配置的 data.max_length")
    sp.add_argument("--batch-size", type=int, default=8)
    sp.add_argument("--device", default="cuda" if torch.cuda.is_available() else "cpu")
    sp.set_defaults(func=cmd_select)
    sl = sub.add_parser("lenstats", help="训练集 token 长度分布（不需要显卡）")
    sl.add_argument("--config", required=True)
    sl.add_argument("--out", required=True)
    sl.set_defaults(func=cmd_lenstats)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
