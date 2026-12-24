"""
文本 AIGC 检测训练入口
======================

用法::

    python -m ml.training.text.train --config ml/configs/text/v0.2.0-fusion-mdeberta.yaml
    python -m ml.training.text.train --config ... --max-train-samples 2000 --epochs 1   # 冒烟

产出（output.checkpoint_dir）::

    best.pth              见 ml/common/checkpoint.py 的 schema，推理服务直接加载
    metrics.json          val / test 指标 + 分场景 / 分增强类型细分
    config.snapshot.yaml  本次训练配置快照（可复现）

训练流程：
  yaml → 采样（场景均衡 + 改写/润色配比）→ 表层特征 scaler 拟合 → 模型（fusion / cls_only）
  → 解冻策略 + 分层 LR → AdamW + cosine warmup → [Focal + R-Drop + FGM + EMA + 溯源多任务 + SupCon]
  → 每 epoch（或 eval_every_steps）在 val 上算 AUROC / F1 → 早停
  → 最优权重上拟合 温度 + Platt → 低假阳阈值 → 落盘

大模型底座（配置里有 model.llm，课程 f4 系列）走另一条分支：底座量化后冻结，只训练 LoRA 与融合头，
两者分开设学习率（train.lr / train.head_lr），优化器由 train.optimizer 指定；checkpoint 只存 LoRA 与各个头，
训练结束时不评测试集。见 ml/common/llm_fusion_model.py 与 docs/reports/course-nlp/实验规范.md §5.4。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import shutil
import sys
import time
from collections import defaultdict

import numpy as np
import torch
import torch.nn as nn
import yaml
from torch.utils.data import DataLoader
from transformers import AutoTokenizer, get_cosine_schedule_with_warmup

from ml.common.checkpoint import save_checkpoint
from ml.common.fusion_model import ARCH_FUSION, FusionAIGCDetector, freeze_backbone_except_last
from ml.common.run_meta import write_run_meta
from ml.common.surface_features import SURFACE_TOKENIZER, require_jieba
from ml.common.surface_features import SURFACE_DIM, SURFACE_FEATURE_VERSION, SurfaceScaler
from ml.datasets.text.schema import SOURCE_FAMILIES
from ml.training.text.calibration import (
    auroc, binary_metrics, calibrate, find_thresholds, tpr_at_fpr,
)
from ml.training.text.data import (
    TextAIGCDataset, augment_mix_sampler, build_collate, fit_surface_scaler,
    load_jsonl, scenario_balanced_sampler, stratified_subset,
)
from ml.training.text.losses import SupConLoss, build_main_criterion, rdrop_kl
from ml.training.text.tricks import EMA, FGM, build_optimizer, build_param_groups, set_seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("train")

# 日志实时落盘：logging 每条记录自带 flush，这里再把 stdout 切成行缓冲，
# 保证 `... | tee train.log` 或 `> train.log` 时能看到逐行进度而不是等进程结束才出现
try:
    sys.stdout.reconfigure(line_buffering=True)
except (AttributeError, ValueError):   # 非常规流（被包装过的 sys.stdout）
    pass


def _peak_mem_gb() -> float:
    """当前进程的显存峰值（GB）；CPU 或 CUDA 未初始化时为 0"""
    if torch.cuda.is_available() and torch.cuda.is_initialized():
        return torch.cuda.max_memory_allocated() / 1024 ** 3
    return 0.0


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def apply_tag_override(cfg: dict, tag: str) -> dict:
    """
    给运行加后缀标签（如 1ep），用于同一配置改了训练轮数等运行期参数的变体，避免覆盖原编号的结果
    输出目录与版本号追加 -{tag}；与 --seed 同时使用时先加标签再加种子，得到 <编号>-{tag}-s{seed}
    @param cfg 已加载的配置字典（原地修改）
    @param tag 标签，只允许字母、数字和短横线
    @return 修改后的配置字典
    """
    if not tag or not all(ch.isalnum() or ch == "-" for ch in tag):
        raise SystemExit(f"--tag 只能包含字母、数字和短横线：{tag!r}")
    ocfg = cfg["output"]
    ocfg["checkpoint_dir"] = ocfg["checkpoint_dir"].rstrip("/\\") + f"-{tag}/"
    if cfg.get("version"):
        cfg["version"] = f"{cfg['version']}-{tag}"
    return cfg


def apply_seed_override(cfg: dict, seed: int) -> dict:
    """
    用命令行种子覆盖配置，用于同一配置的多种子重复实验
    只改训练随机性（模型初始化 / dropout / batch 顺序 / 在线增强）；训练集采样由 data.sample_seed 控制，
    未配置时固定为配置文件原来的 train.seed，保证各种子看到同一份训练样本。
    输出目录与版本号追加 -s{seed} 后缀，避免覆盖默认种子的结果
    @param cfg 已加载的配置字典（原地修改）
    @param seed 新的训练种子
    @return 修改后的配置字典
    """
    tcfg, dcfg, ocfg = cfg["train"], cfg["data"], cfg["output"]
    dcfg.setdefault("sample_seed", int(tcfg.get("seed", 42)))
    tcfg["seed"] = int(seed)
    ocfg["checkpoint_dir"] = ocfg["checkpoint_dir"].rstrip("/\\") + f"-s{seed}/"
    if cfg.get("version"):
        cfg["version"] = f"{cfg['version']}-s{seed}"
    return cfg


def _autocast(precision: str, device: torch.device):
    if device.type != "cuda" or precision == "fp32":
        return contextlib.nullcontext()
    dtype = torch.bfloat16 if precision == "bf16" else torch.float16
    return torch.autocast(device_type="cuda", dtype=dtype)


# ---------------------------------------------------------------------------
# 评估
# ---------------------------------------------------------------------------

@torch.no_grad()
def evaluate(model: FusionAIGCDetector, loader: DataLoader, device: torch.device, precision: str,
             use_surface: bool) -> dict:
    """返回 raw logits（logits[:,1]，与推理侧口径一致）、labels 及分组信息，指标由调用方算。"""
    model.eval()
    logits_all, labels_all, scen_all, aug_all = [], [], [], []
    for batch in loader:
        ids = batch["input_ids"].to(device, non_blocking=True)
        mask = batch["attention_mask"].to(device, non_blocking=True)
        surf = batch["surface"].to(device, non_blocking=True) if use_surface else None
        with _autocast(precision, device):
            logits = model(ids, mask, surface=surf)
        logits_all.append(logits[:, 1].float().cpu().numpy())
        labels_all.append(batch["label"].numpy())
        scen_all.extend(batch["scenario"])
        aug_all.extend(batch["augment"])
    return {
        "logits": np.concatenate(logits_all) if logits_all else np.zeros(0),
        "labels": np.concatenate(labels_all) if labels_all else np.zeros(0, dtype=int),
        "scenario": scen_all,
        "augment": aug_all,
    }


def summarize(ev: dict, probs: np.ndarray | None = None, threshold: float = 0.5) -> dict:
    """ev 来自 evaluate()；probs 为空时用 sigmoid(logit) 粗算。分场景 / 分增强类型细分。"""
    logits, labels = ev["logits"], ev["labels"]
    if len(labels) == 0:
        return {}
    if probs is None:
        probs = 1.0 / (1.0 + np.exp(-logits))
    out = binary_metrics(probs, labels, threshold)
    out["auroc"] = auroc(logits, labels)
    for t in (0.01, 0.05):
        tpr, _ = tpr_at_fpr(logits, labels, t)
        out[f"tpr_at_fpr_{int(t * 100)}pct"] = tpr
    groups: dict[str, dict[str, list[int]]] = {"scenario": defaultdict(list), "augment": defaultdict(list)}
    for i, (sc, ag) in enumerate(zip(ev["scenario"], ev["augment"])):
        groups["scenario"][sc].append(i)
        groups["augment"][ag].append(i)
    for gname, gmap in groups.items():
        out[f"by_{gname}"] = {}
        for key, idx in sorted(gmap.items()):
            idx = np.asarray(idx)
            m = binary_metrics(probs[idx], labels[idx], threshold)
            m["n"] = int(len(idx))
            if labels[idx].min() != labels[idx].max():
                m["auroc"] = auroc(logits[idx], labels[idx])
            out[f"by_{gname}"][key] = m
    return out


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def train(cfg: dict, max_train_samples: int | None = None, epochs_override: int | None = None,
          dry_run: bool = False, train_fraction: float | None = None) -> dict:
    """
    按配置训练一个检测器并落盘 best.pth / metrics.json / run-meta.json
    @param cfg 训练配置（yaml 加载后的字典）
    @param max_train_samples 冒烟用：截断训练集条数（val 同时截到 max(200, n/5)）
    @param epochs_override 覆盖 train.epochs
    @param dry_run 每个 epoch 只跑 3 个微批，不保存权重
    @param train_fraction 扫参用：按类别分层抽取这一比例的训练集，val 保持完整
    @return 最优 checkpoint 对应的指标（metrics.json 的内容）
    """
    mcfg, dcfg, tcfg = cfg["model"], cfg["data"], cfg["train"]
    is_llm = bool(mcfg.get("llm"))      # 大模型底座（f4 系列）：4bit + LoRA，见 ml/common/llm_fusion_model.py
    ccfg, ocfg, mlf = cfg.get("calibration", {}), cfg["output"], cfg.get("mlflow", {})
    seed = int(tcfg.get("seed", 42))
    # 训练集采样种子与训练种子分开：多种子重复实验只改训练随机性，不改训练样本；未配置时与 seed 一致（兼容旧配置）
    sample_seed = int(dcfg.get("sample_seed", seed))
    set_seed(seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    precision = str(tcfg.get("precision", "bf16")).lower()
    if device.type == "cuda" and precision == "bf16" and not torch.cuda.is_bf16_supported():
        precision = "fp16"
    log.info("device=%s precision=%s seed=%d sample_seed=%d", device, precision, seed, sample_seed)

    arch = mcfg.get("arch", ARCH_FUSION)
    use_cnn = arch == ARCH_FUSION and bool(mcfg.get("use_cnn", True))
    use_surface = arch == ARCH_FUSION and bool(mcfg.get("use_surface", True))
    num_sources = len(SOURCE_FAMILIES) if mcfg.get("use_source_head") else 0
    epochs = int(epochs_override or tcfg["epochs"])
    tcfg["epochs"] = epochs   # 写回配置，config.snapshot.yaml 记录的就是实际轮数
    if use_surface:
        require_jieba("融合模型的文体特征支路")

    # ---- 数据
    min_chars = int(dcfg.get("min_chars", 120))
    train_raw = load_jsonl(dcfg["train_jsonl"], min_chars=min_chars)
    val_raw = load_jsonl(dcfg["val_jsonl"], min_chars=min_chars)
    log.info("raw train=%d val=%d", len(train_raw), len(val_raw))
    if dcfg.get("augment_mix"):
        train_raw = augment_mix_sampler(train_raw, dcfg["augment_mix"], seed=sample_seed)
    train_samples = scenario_balanced_sampler(
        train_raw, dcfg.get("scenario_mix", {}), total=dcfg.get("train_total"), seed=sample_seed,
    )
    if train_fraction:
        # 扫参用（实验规范 §5.4）：按类别分层抽一部分训练集，val 保持完整，选参口径与正式训练一致
        train_samples = stratified_subset(train_samples, train_fraction, seed=sample_seed)
        log.info("train_fraction=%.3f：分层抽取后 train=%d（val 不变）", train_fraction, len(train_samples))
    if max_train_samples:
        train_samples = train_samples[:max_train_samples]
        val_raw = val_raw[: max(200, max_train_samples // 5)]
    log.info("sampled train=%d val=%d", len(train_samples), len(val_raw))
    _log_distribution(train_samples)

    local_only = bool(mcfg.get("local_files_only")) or os.path.isdir(mcfg["backbone"])
    # 先打一行再加载：模型/分词器要从 Hub 拉权重时，这里卡住能一眼看出来
    log.info("loading tokenizer: %s (local_files_only=%s)", mcfg["backbone"], local_only)
    tokenizer = AutoTokenizer.from_pretrained(
        mcfg["backbone"], trust_remote_code=True, local_files_only=local_only,
    )
    scaler = fit_surface_scaler(train_samples, seed=sample_seed) if use_surface else SurfaceScaler()

    oa = dcfg.get("online_augment", {}) or {}
    lc = dcfg.get("length_crop", {}) or {}      # 长度截断增强（f 系列），只作用于训练集
    if lc:
        log.info("length_crop: %s", lc)
    train_ds = TextAIGCDataset(
        train_samples, tokenizer, max_length=int(dcfg.get("max_length", 512)), scaler=scaler, use_surface=use_surface,
        augment_prob=float(oa.get("prob", 0.0)),
        augment_kw={k: float(v) for k, v in oa.items() if k.startswith("p_")},
        seed=seed,
        crop_prob=float(lc.get("prob", 0.0)),
        crop_kw={k: int(lc[k]) for k in ("min_chars", "max_chars") if k in lc},
    )
    val_ds = TextAIGCDataset(val_raw, tokenizer, max_length=int(dcfg.get("max_length", 512)), scaler=scaler,
                             use_surface=use_surface, augment_prob=0.0)
    collate = build_collate(tokenizer.pad_token_id or 0)
    nw = int(dcfg.get("num_workers", 2))
    train_loader = DataLoader(train_ds, batch_size=int(tcfg["batch_size"]), shuffle=True, num_workers=nw,
                              pin_memory=device.type == "cuda", collate_fn=collate, drop_last=True)
    val_loader = DataLoader(val_ds, batch_size=int(tcfg["batch_size"]) * 2, shuffle=False, num_workers=nw,
                            pin_memory=device.type == "cuda", collate_fn=collate)

    # ---- 模型
    log.info("building model: %s arch=%s（加载权重中）", mcfg["backbone"], arch)
    head_kw = dict(
        arch=arch,
        classifier_hidden=int(mcfg.get("classifier_hidden", 256)), dropout=float(mcfg.get("dropout", 0.1)),
        cnn_kernels=tuple(mcfg.get("cnn_kernels", (2, 3, 5))), cnn_filters=int(mcfg.get("cnn_filters", 128)),
        surface_dim=SURFACE_DIM, surface_hidden=int(mcfg.get("surface_hidden", 64)),
        num_sources=num_sources, gradient_checkpointing=bool(mcfg.get("gradient_checkpointing")),
        local_files_only=local_only,
        use_cnn=use_cnn, use_surface=use_surface,
    )
    if is_llm:
        from ml.common.llm_fusion_model import LLMFusionDetector
        if float(tcfg.get("fgm_epsilon", 0)) > 0:
            raise SystemExit("大模型底座不支持 FGM（要训练 5 亿多参数的词嵌入）：train.fgm_epsilon 设为 0")
        # 底座冻结、只训 LoRA 与融合头；量化时底座直接加载到显卡，.to() 只搬头部
        model = LLMFusionDetector(backbone=mcfg["backbone"], llm=mcfg["llm"], device=device, **head_kw).to(device)
        frozen, total_layers = model.num_layers, model.num_layers
    else:
        model = FusionAIGCDetector(backbone=mcfg["backbone"], **head_kw).to(device)
        frozen, total_layers = freeze_backbone_except_last(model, int(tcfg.get("unfreeze_layers", 8)))
    if float(tcfg.get("fgm_epsilon", 0)) > 0:
        # FGM 需要 word embedding 的梯度来算扰动方向；部分解冻会把 embeddings 一起冻住，
        # 此前 FGM 因此静默失效（attack 不扰动，却仍多跑一次同样的 forward/backward）。
        # 这里把 word embedding 单独解冻，归入分层 LR 的 bottom 组（小步长）
        for p in model.backbone.get_input_embeddings().parameters():
            p.requires_grad = True
        log.info("FGM 开启：已解冻 word embeddings 以提供扰动梯度")
    n_train = sum(p.numel() for p in model.parameters() if p.requires_grad)
    log.info("arch=%s cnn=%s surface=%s params=%.1fM trainable=%.1fM frozen_layers=%d/%d",
             arch, use_cnn, use_surface, sum(p.numel() for p in model.parameters()) / 1e6, n_train / 1e6, frozen, total_layers)

    if is_llm:
        # 实验规范 §5.4：LoRA 与融合头分开设学习率；权重衰减 LoRA 0、融合头 weight_decay
        groups = model.param_groups(
            lora_lr=float(tcfg["lr"]), head_lr=float(tcfg.get("head_lr", tcfg["lr"])),
            head_weight_decay=float(tcfg.get("weight_decay", 0.01)),
            lora_weight_decay=float(tcfg.get("lora_weight_decay", 0.0)),
        )
        log.info("param groups: %s", [(g["name"], len(g["params"]), g["lr"], g["weight_decay"]) for g in groups])
    else:
        lw = tcfg.get("layerwise_lr") or {}
        groups = build_param_groups(
            model, lr=float(tcfg["lr"]), weight_decay=float(tcfg.get("weight_decay", 0.01)),
            bottom_factor=float(lw.get("bottom", 0.1)), mid_factor=float(lw.get("mid", 0.5)),
            head_factor=float(lw.get("head", 5.0)), n_layers=total_layers or None,
        )
    optimizer = build_optimizer(groups, str(tcfg.get("optimizer", "adamw")), device)
    accum = int(tcfg.get("grad_accum_steps", 1))
    total_steps = max(1, len(train_loader) * epochs // accum)
    scheduler = get_cosine_schedule_with_warmup(
        optimizer, int(total_steps * float(tcfg.get("warmup_ratio", 0.1))), total_steps
    )
    # 进度日志节流：每 log_every 步或每 log_interval_sec 秒打一条（只影响打印频率，不影响训练口径）
    log_every = max(1, int(tcfg.get("log_every_steps", 50)))
    log_interval_sec = float(tcfg.get("log_interval_sec", 30))
    steps_per_epoch = len(train_loader)
    # dry-run 每个 epoch 只走 3 个微批，计划量按实际会跑的量算，进度百分比才有意义
    micro_per_epoch = min(steps_per_epoch, 3) if dry_run else steps_per_epoch
    planned_micro = max(1, micro_per_epoch * epochs)
    planned_opt_steps = max(1, planned_micro // accum)
    log.info("train plan: epochs=%d 微批/epoch=%d 微批/优化步=%d 计划微批=%d 计划优化步=%d 调度总步=%d%s",
             epochs, steps_per_epoch, accum, planned_micro, planned_opt_steps, total_steps,
             "（dry-run：每 epoch 只跑 3 个微批）" if dry_run else "")
    grad_scaler = torch.cuda.amp.GradScaler(enabled=(device.type == "cuda" and precision == "fp16"))

    criterion = build_main_criterion(tcfg.get("loss", "focal"), focal_gamma=float(tcfg.get("focal_gamma", 2.0)),
                                     focal_alpha=float(tcfg.get("focal_alpha", 0.25)),
                                     label_smoothing_eps=float(tcfg.get("label_smoothing_eps", 0.1)))
    source_criterion = nn.CrossEntropyLoss()
    rdrop_alpha = float(tcfg.get("rdrop_alpha", 0.0))
    src_w = float(tcfg.get("source_loss_weight", 0.0)) if num_sources else 0.0
    con_w = float(tcfg.get("contrastive_weight", 0.0))
    supcon = SupConLoss(float(tcfg.get("contrastive_temperature", 0.07))) if con_w > 0 else None
    ema = EMA(model, float(tcfg["ema_decay"])) if float(tcfg.get("ema_decay", 0)) > 0 else None
    fgm = FGM(model, float(tcfg["fgm_epsilon"])) if float(tcfg.get("fgm_epsilon", 0)) > 0 else None
    fgm_every = max(1, int(tcfg.get("fgm_every", 2)))
    fgm_warned = False

    # ---- MLflow（可选）
    mlrun = None
    if mlf.get("enabled") and not dry_run:
        try:
            import mlflow
            mlflow.set_tracking_uri(mlf.get("tracking_uri", "http://localhost:5000"))
            mlflow.set_experiment(mlf.get("experiment", "text_detector"))
            mlrun = mlflow.start_run(run_name=mlf.get("run_name", cfg.get("version")))
            mlflow.log_params({f"model.{k}": v for k, v in mcfg.items()})
            mlflow.log_params({f"train.{k}": v for k, v in tcfg.items() if not isinstance(v, dict)})
        except Exception as e:  # MLflow 不可用不阻塞训练
            log.warning("mlflow 不可用：%s", e)
            mlrun = None

    out_dir = ocfg["checkpoint_dir"]
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "config.snapshot.yaml"), "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)

    metric_key = tcfg.get("metric_for_best", "val_auroc").replace("val_", "")
    patience = int(tcfg.get("early_stop_patience", 2))
    eval_every = int(tcfg.get("eval_every_steps", 0))
    best_score, bad_epochs, best_metrics, global_step = -1.0, 0, {}, 0
    best_state_path = os.path.join(out_dir, "best.pth")
    t0 = time.time()

    def forward_loss(batch: dict) -> tuple[torch.Tensor, torch.Tensor]:
        ids = batch["input_ids"].to(device, non_blocking=True)
        mask = batch["attention_mask"].to(device, non_blocking=True)
        labels = batch["label"].to(device, non_blocking=True)
        surf = batch["surface"].to(device, non_blocking=True) if use_surface else None
        need_extra = bool(src_w or supcon)

        def run_model():
            """
            统一模型输出为 (logits, source_logits, emb) 三元组
            @return 不需要溯源 / 对比表示时后两项为 None（模型此时只返回 logits 张量，直接解包会报错）
            """
            out = model(ids, mask, surf, return_source=need_extra, return_emb=need_extra)
            return out if isinstance(out, tuple) else (out, None, None)

        with _autocast(precision, device):
            if rdrop_alpha > 0:
                l1, s1, e1 = run_model()
                l2, s2, e2 = run_model()
                loss = 0.5 * (criterion(l1, labels) + criterion(l2, labels)) + rdrop_alpha * rdrop_kl(l1, l2)
                logits, src_logits, emb = l1, s1, (None if e1 is None else 0.5 * (e1 + e2))
                if src_w and s1 is not None:
                    sid = batch["source_id"].to(device)
                    loss = loss + src_w * 0.5 * (source_criterion(s1, sid) + source_criterion(s2, sid))
            else:
                logits, src_logits, emb = run_model()
                loss = criterion(logits, labels)
                if src_w and src_logits is not None:
                    loss = loss + src_w * source_criterion(src_logits, batch["source_id"].to(device))
            if supcon is not None and emb is not None:
                loss = loss + con_w * supcon(emb, labels)
        return loss, logits

    def run_eval_and_maybe_save(tag: str) -> dict:
        nonlocal best_score, bad_epochs, best_metrics
        if ema:
            ema.apply_shadow()
        ev = evaluate(model, val_loader, device, precision, use_surface)
        params, probs = calibrate(ev["logits"], ev["labels"], int(ccfg.get("temperature_max_iter", 200)),
                                  float(ccfg.get("platt_c", 1.0)))
        m = summarize(ev, probs)
        m["ece_before"], m["ece_after"] = params.ece_before, params.ece_after
        m["temperature"], m["platt_a"], m["platt_b"] = params.temperature, params.platt_a, params.platt_b
        score = float(m.get(metric_key, m.get("auroc", 0.0)))
        log.info("[%s] val auroc=%.4f f1=%.4f macro_f1=%.4f acc=%.4f tpr@fpr1=%.3f ece=%.4f→%.4f T=%.3f a=%.3f b=%.3f",
                 tag, m["auroc"], m["f1"], m["macro_f1"], m["accuracy"], m["tpr_at_fpr_1pct"],
                 params.ece_before, params.ece_after, params.temperature, params.platt_a, params.platt_b)
        for key, gm in m.get("by_augment", {}).items():
            log.info("    augment=%-18s n=%-6d recall=%.3f f1=%.3f", key, gm["n"], gm["recall"], gm["f1"])
        if mlrun:
            import mlflow
            mlflow.log_metrics({f"val_{k}": v for k, v in m.items() if isinstance(v, (int, float)) and not math.isnan(v)},
                               step=global_step)
        if score > best_score:
            best_score, bad_epochs = score, 0
            thresholds = find_thresholds(probs, ev["labels"], tuple(ccfg.get("target_fprs", (0.01, 0.05))))
            best_metrics = {"val": m, "thresholds": thresholds, "best_step": global_step, "tag": tag}
            hparams = {
                "version": cfg.get("version"), "codename": cfg.get("codename"),
                "backbone": mcfg["backbone"], "arch": arch, "max_length": int(dcfg.get("max_length", 512)),
                "classifier_hidden": int(mcfg.get("classifier_hidden", 256)), "dropout": float(mcfg.get("dropout", 0.1)),
                "cnn_kernels": list(mcfg.get("cnn_kernels", (2, 3, 5))), "cnn_filters": int(mcfg.get("cnn_filters", 128)),
                "surface_hidden": int(mcfg.get("surface_hidden", 64)), "surface_dim": SURFACE_DIM,
                "surface_feature_version": SURFACE_FEATURE_VERSION, "surface_scaler": scaler.to_dict(),
                "use_cnn": use_cnn, "use_surface": use_surface,
                "num_sources": num_sources, "source_families": list(SOURCE_FAMILIES) if num_sources else [],
                "num_classes": 2, "seed": seed, "sample_seed": sample_seed,
                "trained_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if is_llm:
                hparams["llm"] = model.llm_hparams()     # 加载时据此重建底座（量化、加载层数、LoRA 结构）
            if not dry_run:
                save_checkpoint(best_state_path, model, hparams, params.temperature, params.platt_a, params.platt_b,
                                thresholds, best_metrics)
                log.info("    -> saved %s (thresholds=%s)", best_state_path,
                         {k: round(v, 3) for k, v in thresholds.items()})
        else:
            bad_epochs += 1
        if ema:
            ema.restore()
        model.train()
        return m

    # ---- 训练循环
    model.train()
    stop = False
    micro_done, last_log = 0, time.time()
    for epoch in range(epochs):
        run_loss, run_correct, run_n = 0.0, 0, 0
        t_epoch = time.time()   # speed 按本 epoch 的样本数 / 本 epoch 耗时计算（run_n 每个 epoch 清零）
        optimizer.zero_grad(set_to_none=True)
        for step, batch in enumerate(train_loader):
            loss, logits = forward_loss(batch)
            grad_scaler.scale(loss / accum).backward()

            if fgm is not None and step % fgm_every == 0:
                if fgm.attack() > 0:
                    adv_loss, _ = forward_loss(batch)
                    grad_scaler.scale(adv_loss / accum).backward()
                elif not fgm_warned:
                    log.warning("FGM 未找到可扰动的 embedding（%s），本次及之后跳过对抗 forward", fgm.target)
                    fgm_warned = True
                fgm.restore()

            if (step + 1) % accum == 0:
                grad_scaler.unscale_(optimizer)
                torch.nn.utils.clip_grad_norm_(model.parameters(), float(tcfg.get("grad_clip", 1.0)))
                grad_scaler.step(optimizer)
                grad_scaler.update()
                scheduler.step()
                optimizer.zero_grad(set_to_none=True)
                if ema:
                    ema.update()
                global_step += 1
                if eval_every and global_step % eval_every == 0:
                    run_eval_and_maybe_save(f"ep{epoch + 1}-step{global_step}")
                    if bad_epochs >= patience:
                        stop = True
                        break

            run_loss += float(loss.item())
            run_correct += int((logits.argmax(-1).cpu() == batch["label"]).sum())
            run_n += len(batch["label"])
            micro_done += 1
            now = time.time()
            # 固定间隔（步数或秒数）打印，最后一批也打一条，便于确认进度到底停在哪
            if step % log_every == 0 or (now - last_log) >= log_interval_sec or step + 1 == steps_per_epoch:
                log.info("ep %d/%d step %d/%d (%.1f%%) loss=%.4f acc=%.3f lr=%.2e speed=%.1f samples/s "
                         "elapsed=%.0fs peak_mem=%.2fGB",
                         epoch + 1, epochs, step + 1, steps_per_epoch, 100.0 * micro_done / planned_micro,
                         run_loss / (step + 1), run_correct / max(run_n, 1), scheduler.get_last_lr()[0],
                         run_n / max(now - t_epoch, 1e-6), now - t0, _peak_mem_gb())
                last_log = now
            if dry_run and step >= 2:
                break
        if stop:
            log.info("early stop (patience=%d)", patience)
            break
        run_eval_and_maybe_save(f"ep{epoch + 1}")
        if bad_epochs >= patience:
            log.info("early stop after epoch %d (patience=%d)", epoch + 1, patience)
            break

    log.info("训练结束：微批 %d/%d（%.1f%%）优化步=%d/%d 总耗时=%.1fs peak_mem=%.2fGB",
             micro_done, planned_micro, 100.0 * micro_done / planned_micro,
             global_step, planned_opt_steps, time.time() - t0, _peak_mem_gb())

    # ---- test（可选）
    test_path = dcfg.get("test_jsonl")
    if is_llm and test_path:
        # 训练进程里再加载一份 7B 底座会爆显存；评测统一走 course_nlp.sh eval
        log.info("大模型底座跳过训练结束时的 test 评估（%s），评测请用 course_nlp.sh eval", test_path)
        test_path = None
    if test_path and os.path.exists(test_path) and os.path.exists(best_state_path) and not dry_run:
        from ml.common.checkpoint import load_detector_from_checkpoint
        best = load_detector_from_checkpoint(best_state_path, device=device)
        test_raw = load_jsonl(test_path, min_chars=min_chars)
        test_ds = TextAIGCDataset(test_raw, best.tokenizer, best.max_length, best.scaler, best.uses_surface, 0.0)
        test_loader = DataLoader(test_ds, batch_size=int(tcfg["batch_size"]) * 2, collate_fn=collate, num_workers=nw)
        ev = evaluate(best.model, test_loader, device, precision, best.uses_surface)
        from ml.training.text.calibration import CalibrationParams, apply_calibration
        probs = apply_calibration(ev["logits"], CalibrationParams(best.temperature, best.platt_a, best.platt_b))
        best_metrics["test"] = summarize(ev, probs, threshold=best.thresholds.get("default_0_5", 0.5))
        log.info("[test] auroc=%.4f f1=%.4f macro_f1=%.4f acc=%.4f tpr@fpr1=%.3f",
                 best_metrics["test"]["auroc"], best_metrics["test"]["f1"], best_metrics["test"]["macro_f1"], best_metrics["test"]["accuracy"],
                 best_metrics["test"]["tpr_at_fpr_1pct"])

    best_metrics["train_time_sec"] = round(time.time() - t0, 1)
    best_metrics["train_samples"] = len(train_samples)
    with open(os.path.join(out_dir, "metrics.json"), "w", encoding="utf-8") as f:
        json.dump(best_metrics, f, ensure_ascii=False, indent=2, default=float)
    if not dry_run:
        meta = {"stage": "train", "version": cfg.get("version"), "seed": seed,
                "sample_seed": sample_seed, "train_time_sec": best_metrics["train_time_sec"],
                "train_samples": len(train_samples), "epochs": epochs, "precision": precision,
                "gradient_checkpointing": bool(mcfg.get("gradient_checkpointing")),
                "surface_tokenizer": SURFACE_TOKENIZER if use_surface else None}
        if train_fraction:
            meta["train_fraction"] = train_fraction
        if is_llm:
            meta["llm"] = model.llm_hparams()      # 含 pool_layers、LoRA 结构、实际加载层数
        write_run_meta(out_dir, meta)
    if mlrun:
        import mlflow
        mlflow.log_artifact(os.path.join(out_dir, "metrics.json"))
        mlflow.end_run()
    log.info("done. best %s=%.4f → %s", metric_key, best_score, best_state_path)
    return best_metrics


def _log_distribution(samples) -> None:
    by_sc, by_aug, by_src = defaultdict(int), defaultdict(int), defaultdict(int)
    pos = 0
    for s in samples:
        by_sc[s.scenario] += 1
        by_aug[s.augment] += 1
        by_src[s.source] += 1
        pos += s.label
    log.info("label: ai=%d human=%d", pos, len(samples) - pos)
    log.info("scenario: %s", dict(sorted(by_sc.items())))
    log.info("augment: %s", dict(sorted(by_aug.items())))
    log.info("source: %s", dict(sorted(by_src.items())))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--config", required=True, help="ml/configs/text/*.yaml")
    p.add_argument("--max-train-samples", type=int, default=None, help="冒烟用：截断训练集")
    p.add_argument("--epochs", type=int, default=None, help="覆盖 yaml 里的 epochs")
    p.add_argument("--dry-run", action="store_true", help="只跑几个 step 验证链路，不落盘")
    p.add_argument("--seed", type=int, default=None,
                   help="多种子重复实验：覆盖 train.seed，输出目录与版本号追加 -s{seed}；训练采样不变")
    p.add_argument("--tag", default=None, help="运行变体标签（如 1ep），输出目录与版本号追加 -{tag}")
    p.add_argument("--grad-ckpt", action="store_true",
                   help="开启梯度检查点（显存不足时用，不改变计算结果），写入配置快照")
    p.add_argument("--train-fraction", type=float, default=None,
                   help="扫参用：按类别分层抽取这一比例的训练集，val 保持完整（实验规范 §5.4）")
    args = p.parse_args()
    if args.train_fraction is not None and not 0 < args.train_fraction <= 1:
        raise SystemExit(f"--train-fraction 必须在 (0, 1]：{args.train_fraction}")
    cfg = load_config(args.config)
    if args.grad_ckpt:
        cfg["model"]["gradient_checkpointing"] = True
    if args.tag:
        apply_tag_override(cfg, args.tag)
    if args.seed is not None:
        apply_seed_override(cfg, args.seed)
    train(cfg, max_train_samples=args.max_train_samples, epochs_override=args.epochs, dry_run=args.dry_run,
          train_fraction=args.train_fraction)


if __name__ == "__main__":
    main()
