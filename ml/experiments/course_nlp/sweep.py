"""
f4a 扫参（实验规范 §5.4，只用 val）与 f4 训练前的配置核对
=====================================================

网格：LoRA 学习率 {5e-5, 1e-4, 2e-4} × LoRA 秩 {8, 16, 32}（alpha 固定为 2r），共 9 组。
每组以 f4a 为底，只改这两项，另把 eval_every_steps 设为 0（20% 训练集约 100 个优化步，只在 epoch 末评一次 val）；
训练时按 seed 42 分层抽取 20% 训练集（train.py --train-fraction），val 保持完整，训 1 epoch。

选法（事先固定）：val AUROC 最高；与最高值相差不到 0.001 的几组里取 val Macro-F1（校准后 0.5 阈值）最高的；
再并列时取秩小、学习率小的。这 9 组不进结果表，日志与选择依据随 pack 回传。
选定的 lr / r / alpha 写进 f4a / f4b / f4c 配置后冻结；check 子命令在训练 f4 前核对配置确实已写入。

子命令::

    python -m ml.experiments.course_nlp.sweep configs --config ml/configs/text/course/course-f4a-qwen-fusion.yaml \\
        --out ml/checkpoints/text/course/sweep-f4a          # 生成 9 份配置，由 course_nlp.sh sweep 逐个训练
    python -m ml.experiments.course_nlp.sweep summary --out ml/checkpoints/text/course/sweep-f4a
    python -m ml.experiments.course_nlp.sweep check --config ml/configs/text/course/course-f4b-qwen-mid.yaml \\
        --root ml/checkpoints/text/course

产出：<out>/configs/*.yaml、<out>/<组名>/（各组训练产物）、<out>/sweep-summary.json 与 sweep-summary.md。
"""
from __future__ import annotations

import argparse
import copy
import glob
import json
import math
import os

import yaml

from ml.experiments.course_nlp.report import dump_json

LRS = (5e-5, 1e-4, 2e-4)
RANKS = (8, 16, 32)
FRACTION = 0.2
TIE = 0.001                   # AUROC 相差不到它算并列
SWEEP_DIR = "sweep-f4a"       # 相对产物根目录
LAYERSEL_DIR = "layersel"


def fmt_lr(lr: float) -> str:
    """
    学习率的短写法，用于组名
    @param lr 学习率
    @return 如 1e-4、5e-5
    """
    mant, exp = f"{lr:.0e}".split("e")
    return f"{mant}e{int(exp)}"


def point_name(lr: float, r: int) -> str:
    """
    扫参组名
    @param lr LoRA 学习率
    @param r LoRA 秩
    @return 如 lr1e-4-r16
    """
    return f"lr{fmt_lr(lr)}-r{int(r)}"


def load_yaml(path: str) -> dict:
    """
    读 yaml
    @param path 路径
    @return 字典
    """
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def make_point_config(base: dict, base_path: str, lr: float, r: int, out_root: str, fraction: float) -> dict:
    """
    以 f4a 配置为底生成一组扫参配置：只改 LoRA 学习率、秩（alpha=2r）、评估间隔、版本号和输出目录
    @param base f4a 配置
    @param base_path f4a 配置路径（记录用）
    @param lr LoRA 学习率
    @param r LoRA 秩
    @param out_root 扫参输出根目录
    @param fraction 训练集抽取比例（只记录；实际由 train.py --train-fraction 生效）
    @return 新配置
    """
    if not (base.get("model") or {}).get("llm"):
        raise SystemExit(f"{base_path} 不是大模型底座配置（缺 model.llm）")
    cfg = copy.deepcopy(base)
    name = point_name(lr, r)
    cfg["version"] = f"{base['version']}-sweep-{name}"
    cfg["train"]["lr"] = float(lr)
    cfg["train"]["eval_every_steps"] = 0
    lora = cfg["model"]["llm"].setdefault("lora", {})
    lora["r"], lora["alpha"] = int(r), 2 * int(r)
    cfg["output"]["checkpoint_dir"] = f"{out_root.rstrip('/')}/{name}/"
    cfg["sweep"] = {"name": name, "lr": float(lr), "r": int(r), "alpha": 2 * int(r),
                    "train_fraction": float(fraction), "base_config": base_path}
    return cfg


def cmd_configs(args: argparse.Namespace) -> None:
    """
    生成 9 份扫参配置；已有同名配置且内容不同（f4a 配置在扫参中途改过）时拒绝覆盖
    @param args 命令行参数
    """
    base = load_yaml(args.config)
    cdir = os.path.join(args.out, "configs")
    os.makedirs(cdir, exist_ok=True)
    for lr in LRS:
        for r in RANKS:
            cfg = make_point_config(base, args.config, lr, r, args.out, args.fraction)
            text = yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False)
            path = os.path.join(cdir, f"{cfg['sweep']['name']}.yaml")
            if os.path.exists(path):
                with open(path, encoding="utf-8") as f:
                    if f.read() != text:
                        raise SystemExit(f"{path} 与按当前 f4a 配置生成的内容不同：f4a 配置在扫参中途改过。"
                                         f"恢复配置，或删除 {args.out} 后整组重跑")
                continue
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
    print(f"扫参配置：{cdir}（{len(LRS) * len(RANKS)} 组）")


def collect_points(out_root: str) -> list[dict]:
    """
    读取各组的配置与 metrics.json
    @param out_root 扫参输出根目录
    @return 每组一行；未完成的组 status=missing
    """
    rows = []
    for path in sorted(glob.glob(os.path.join(out_root, "configs", "*.yaml"))):
        cfg = load_yaml(path)
        sw = cfg["sweep"]
        row = {"name": sw["name"], "lr": float(sw["lr"]), "r": int(sw["r"]), "alpha": int(sw["alpha"]),
               "max_length": int(cfg["data"].get("max_length", 512)), "status": "missing"}
        mpath = os.path.join(out_root, sw["name"], "metrics.json")
        if os.path.exists(mpath):
            with open(mpath, encoding="utf-8") as f:
                m = json.load(f)
            val = m.get("val") or {}
            if "auroc" in val:
                row.update({"status": "done", "val_auroc": float(val["auroc"]),
                            "val_macro_f1": float(val.get("macro_f1", float("nan"))),
                            "best_step": m.get("best_step"), "train_samples": m.get("train_samples"),
                            "train_time_sec": m.get("train_time_sec")})
        rows.append(row)
    return rows


def choose(rows: list[dict], tie: float = TIE) -> tuple[dict, list[dict]]:
    """
    选参：AUROC 最高；相差不到 tie 的组里取 Macro-F1 最高；再并列取秩小、学习率小
    @param rows collect_points 的结果（须全部完成）
    @param tie 并列容差
    @return (选中的组, 并列候选)
    """
    done = [r for r in rows if r["status"] == "done" and not math.isnan(r["val_auroc"])]
    if not done:
        raise SystemExit("没有可用的扫参结果")
    best = max(r["val_auroc"] for r in done)
    cands = [r for r in done if r["val_auroc"] >= best - tie]
    f1 = lambda r: -1.0 if math.isnan(r["val_macro_f1"]) else r["val_macro_f1"]   # noqa: E731
    cands.sort(key=lambda r: (-f1(r), r["r"], r["lr"]))
    return cands[0], cands


def render_md(summary: dict) -> str:
    """
    扫参汇总的 markdown
    @param summary sweep-summary.json 的内容
    @return markdown 文本
    """
    sel = summary["selected"]
    lines = [
        "# f4a 扫参汇总（只用 val，实验规范 §5.4）", "",
        f"- 网格：LoRA 学习率 {', '.join(fmt_lr(x) for x in LRS)} × 秩 {', '.join(map(str, RANKS))}（alpha = 2r）",
        f"- 训练集：按 seed 42 分层抽取 {summary['train_fraction']:.0%}，1 epoch；val 完整",
        f"- 选法：{summary['rule']}", "",
        "| 组 | lr | r | alpha | val AUROC | val Macro-F1 | 最优步 | 训练样本 | 耗时 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    cand = {c["name"] for c in summary["candidates"]}
    for r in summary["points"]:
        mark = "**✓**" if r["name"] == sel["name"] else ("≈" if r["name"] in cand else "")
        t = r.get("train_time_sec")
        lines.append(f"| {r['name']} {mark} | {fmt_lr(r['lr'])} | {r['r']} | {r['alpha']} | {r['val_auroc']:.4f} | "
                     f"{r['val_macro_f1']:.4f} | {r.get('best_step')} | {r.get('train_samples')} | "
                     f"{(t / 60 if t else float('nan')):.1f} min |")
    lines += ["", "≈ 表示 AUROC 与最高值相差不到 0.001 的并列候选；✓ 为选中的一组。", "",
              "把下面三项写进 course-f4a-qwen-fusion.yaml、course-f4b-qwen-mid.yaml、course-f4c-qwen-mid-cls.yaml，提交后冻结：",
              "", "```yaml", f"train.lr: {sel['lr']}", f"model.llm.lora.r: {sel['r']}",
              f"model.llm.lora.alpha: {sel['alpha']}", "```", ""]
    return "\n".join(lines)


def cmd_summary(args: argparse.Namespace) -> None:
    """
    汇总 9 组结果并选参；有未完成的组时拒绝选择
    @param args 命令行参数
    """
    rows = collect_points(args.out)
    if len(rows) != len(LRS) * len(RANKS):
        raise SystemExit(f"{args.out}/configs 下应有 {len(LRS) * len(RANKS)} 份配置，实际 {len(rows)}")
    missing = [r["name"] for r in rows if r["status"] != "done"]
    if missing:
        raise SystemExit(f"以下组还没跑完（缺 metrics.json）：{', '.join(missing)}")
    sel, cands = choose(rows)
    frac = None
    meta_path = os.path.join(args.out, sel["name"], "run-meta.json")
    if os.path.exists(meta_path):
        with open(meta_path, encoding="utf-8") as f:
            frac = json.load(f).get("train_fraction")
    summary = {
        "stage": "sweep", "train_fraction": float(frac if frac is not None else FRACTION),
        "rule": f"val AUROC 最高；相差不到 {TIE} 的组里取 val Macro-F1 最高；再并列取秩小、学习率小",
        "points": rows, "candidates": cands,
        "selected": {"name": sel["name"], "lr": sel["lr"], "r": sel["r"], "alpha": sel["alpha"],
                     "max_length": sel["max_length"]},
    }
    dump_json(summary, os.path.join(args.out, "sweep-summary.json"))
    md = render_md(summary)
    with open(os.path.join(args.out, "sweep-summary.md"), "w", encoding="utf-8", newline="\n") as f:
        f.write(md)
    print(md)


def check_config(cfg: dict, root: str) -> list[str]:
    """
    核对 f4 配置是否已写入扫参与选层结果（实验规范 §5.4、§3.2：选定值写进配置后冻结）
    @param cfg f4 配置
    @param root 产物根目录（含 sweep-f4a/ 与 layersel/）
    @return 问题列表；为空表示通过
    """
    llm = (cfg.get("model") or {}).get("llm")
    if not llm:
        return ["不是大模型底座配置（缺 model.llm）"]
    problems = []
    max_len = int(cfg["data"].get("max_length", 512))
    spath = os.path.join(root, SWEEP_DIR, "sweep-summary.json")
    if not os.path.exists(spath):
        problems.append(f"还没有扫参结果 {spath}：先运行 course_nlp.sh sweep")
    else:
        with open(spath, encoding="utf-8") as f:
            sel = json.load(f)["selected"]
        lora = llm.get("lora") or {}
        if not math.isclose(float(cfg["train"]["lr"]), float(sel["lr"]), rel_tol=1e-9):
            problems.append(f"train.lr={cfg['train']['lr']}，扫参选的是 {sel['lr']}")
        if int(lora.get("r", -1)) != int(sel["r"]) or int(lora.get("alpha", -1)) != int(sel["alpha"]):
            problems.append(f"model.llm.lora r/alpha={lora.get('r')}/{lora.get('alpha')}，扫参选的是 {sel['r']}/{sel['alpha']}")
        if int(sel.get("max_length", max_len)) != max_len:
            problems.append(f"data.max_length={max_len}，扫参时是 {sel['max_length']}（最大长度必须在任何 f4 实验前定下）")
    if llm.get("pool") == "mid":
        lpath = os.path.join(root, LAYERSEL_DIR, "layersel.json")
        if not os.path.exists(lpath):
            problems.append(f"还没有选层结果 {lpath}：先运行 course_nlp.sh layersel")
        else:
            with open(lpath, encoding="utf-8") as f:
                ls = json.load(f)
            if list(llm.get("pool_layers") or []) != list(ls["pool_layers"]):
                problems.append(f"model.llm.pool_layers={llm.get('pool_layers')}，选层结果是 {ls['pool_layers']}")
            if int(ls.get("max_length", max_len)) != max_len:
                problems.append(f"data.max_length={max_len}，选层时是 {ls['max_length']}：改了最大长度要重跑 layersel")
    return problems


def cmd_check(args: argparse.Namespace) -> None:
    """
    训练 f4 前的核对；不通过时以退出码 2 结束
    @param args 命令行参数
    """
    problems = check_config(load_yaml(args.config), args.root)
    if problems:
        print(f"!!!! {args.config} 还没有写入扫参 / 选层结果（实验规范 §5.4、§3.2）：")
        for p in problems:
            print(f"  - {p}")
        print("确需跳过（如崩溃重跑以外的特殊情况）可设 SKIP_F4_CHECK=1，并在结果备注中写明")
        raise SystemExit(2)
    print(f"{args.config}：扫参 / 选层结果已写入，核对通过")


def main() -> None:
    """命令行入口"""
    ap = argparse.ArgumentParser(description="f4a 扫参与 f4 配置核对")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sc = sub.add_parser("configs", help="生成 9 份扫参配置")
    sc.add_argument("--config", required=True, help="f4a 配置")
    sc.add_argument("--out", required=True, help="扫参输出根目录")
    sc.add_argument("--fraction", type=float, default=FRACTION, help="训练集抽取比例（只记录在配置里）")
    sc.set_defaults(func=cmd_configs)
    ss = sub.add_parser("summary", help="汇总并选参")
    ss.add_argument("--out", required=True)
    ss.set_defaults(func=cmd_summary)
    sk = sub.add_parser("check", help="训练 f4 前核对配置")
    sk.add_argument("--config", required=True)
    sk.add_argument("--root", required=True, help="产物根目录（ml/checkpoints/text/course）")
    sk.set_defaults(func=cmd_check)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
