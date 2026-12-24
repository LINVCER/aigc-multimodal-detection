"""
f4 冒烟准备（course_nlp.sh smoke-f4 调用）：生成临时配置和小样本数据，在 24 GB 显卡上把 f4 整条链路走一遍
==========================================================================================

- f4a：原配置只改版本号、输出目录、val 路径（小样本）和评估间隔（每个优化步评一次，覆盖步内评估与保存）；
- f4b：在上面的基础上改 pool=mid，窗口用占位值 [N/2-2, N/2+2]（只验证"只加载前 b 层 + 窗口平均"的链路，
  不代表选层结果，也不写进任何正式配置）；
- 小样本：val 每类 32 条、每套评测集 48 条，按标签分层随机抽取（seed 42），写到临时目录。
训练用 --max-train-samples 64（16 个微批 → 2 个优化步）；之后在小样本上跑 eval、f3-lencal 与 f5-mil。
产物都在临时目录，不进入正式结果。

用法::

    python -m ml.experiments.course_nlp.smoke_f4 --config ml/configs/text/course/course-f4a-qwen-fusion.yaml \\
        --data-dir ml/datasets/text/data/detectrl --out /tmp/xxx
"""
from __future__ import annotations

import argparse
import copy
import glob
import json
import os
import random

import yaml


def stratified_lines(path: str, per_class: int, seed: int) -> list[str]:
    """
    按标签分层随机抽取 jsonl 行（原样保留，不经 TextSample 往返）
    @param path jsonl 路径
    @param per_class 每类最多抽多少条
    @param seed 随机种子
    @return 抽出的行（已打乱）
    """
    by_label: dict[int, list[str]] = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip():
                by_label.setdefault(int(json.loads(line)["label"]), []).append(line.rstrip("\n"))
    rng = random.Random(seed)
    out = []
    for lab in sorted(by_label):
        pool = by_label[lab]
        out.extend(rng.sample(pool, min(per_class, len(pool))))
    rng.shuffle(out)
    return out


def write_lines(path: str, lines: list[str]) -> None:
    """
    写 jsonl
    @param path 输出路径
    @param lines 行
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def placeholder_window(num_layers: int) -> list[int]:
    """
    冒烟用的占位窗口：取中间层附近 5 层，截到 [1, N]
    @param num_layers 底座层数
    @return [起, 止]
    """
    mid = max(1, num_layers // 2)
    return [max(1, mid - 2), min(num_layers, mid + 2)]


def main() -> None:
    """命令行入口"""
    ap = argparse.ArgumentParser(description="f4 冒烟：生成临时配置与小样本数据")
    ap.add_argument("--config", required=True, help="f4a 配置")
    ap.add_argument("--data-dir", required=True, help="含 val.jsonl 与 evalsets/ 的数据目录")
    ap.add_argument("--out", required=True, help="临时目录")
    ap.add_argument("--val-per-class", type=int, default=32)
    ap.add_argument("--eval-per-set", type=int, default=48, help="每套评测集的条数（两类各一半）")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    from transformers import AutoConfig

    with open(args.config, encoding="utf-8") as f:
        base = yaml.safe_load(f)
    mcfg = base["model"]
    if not mcfg.get("llm"):
        raise SystemExit(f"{args.config} 不是大模型底座配置（缺 model.llm）")
    local_only = bool(mcfg.get("local_files_only")) or os.path.isdir(mcfg["backbone"])
    num_layers = int(AutoConfig.from_pretrained(mcfg["backbone"], local_files_only=local_only).num_hidden_layers)

    out = os.path.abspath(args.out)
    data_dir = os.path.join(out, "data")
    write_lines(os.path.join(data_dir, "val.jsonl"),
                stratified_lines(os.path.join(args.data_dir, "val.jsonl"), args.val_per_class, args.seed))
    files = sorted(glob.glob(os.path.join(args.data_dir, "evalsets", "eval_*.jsonl")))
    if not files:
        raise SystemExit(f"{args.data_dir}/evalsets 下没有 eval_*.jsonl")
    for path in files:
        write_lines(os.path.join(data_dir, "evalsets", os.path.basename(path)),
                    stratified_lines(path, args.eval_per_set // 2, args.seed))

    f4a = copy.deepcopy(base)
    f4a["version"] = f"{base['version']}-smoke"
    f4a["data"]["val_jsonl"] = os.path.join(data_dir, "val.jsonl").replace("\\", "/")
    f4a["data"]["test_jsonl"] = None
    f4a["train"]["eval_every_steps"] = 1
    f4a["output"]["checkpoint_dir"] = os.path.join(out, "f4a").replace("\\", "/") + "/"
    f4b = copy.deepcopy(f4a)
    window = placeholder_window(num_layers)
    f4b["version"] = f"{base['version']}-smoke-mid"
    f4b["model"]["llm"]["pool"], f4b["model"]["llm"]["pool_layers"] = "mid", window
    f4b["output"]["checkpoint_dir"] = os.path.join(out, "f4b").replace("\\", "/") + "/"
    for name, cfg in (("f4a", f4a), ("f4b", f4b)):
        with open(os.path.join(out, f"{name}.yaml"), "w", encoding="utf-8", newline="\n") as f:
            yaml.safe_dump(cfg, f, allow_unicode=True, sort_keys=False)
    print(f"冒烟配置：{out}/f4a.yaml、{out}/f4b.yaml（占位窗口 {window}，底座 {num_layers} 层）；小样本数据：{data_dir}")


if __name__ == "__main__":
    main()
