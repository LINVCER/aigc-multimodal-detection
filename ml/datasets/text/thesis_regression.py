"""
论文入库回归集
==============

把一批「已人工确认过」的论文（试点 + 历次出过问题的样本）冻结成回归集。之后每改一次 ingest_thesis 的规则，
先跑 check：整篇跳过原因不变、入集段数在容差内、冻结时挑的锚点原文仍完整产出、残留规则零命中，才允许合并。
防的是「修好 A 校的版式、弄坏 B 校的版式」。

用法::

    # 冻结：人工抽查确认这批产出没问题后执行，生成期望文件（含原文片段，放在 raw/ 下，不进 git）
    python -m ml.datasets.text.thesis_regression freeze --in ml/datasets/text/raw/thesis_regression \\
        --manifest ml/datasets/text/raw/thesis_regression/manifest.csv \\
        --expect ml/datasets/text/raw/thesis_regression/expect.json

    # 检查：改完规则后跑，不通过退出码 1
    python -m ml.datasets.text.thesis_regression check --in ... --manifest ... --expect ...

    python -m ml.datasets.text.thesis_regression --selftest

规则改动后结果「变好了」（例如多救回一篇）也会报差异，人工确认后重新 freeze。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections import defaultdict

from ml.datasets.text import ingest_thesis
from ml.datasets.text.validate_dataset import check_row

ANCHORS_PER_DOC = 3
ANCHOR_CHARS = 30


def run_ingest(inp: str, manifest: str | None, extra: list[str]) -> tuple[dict, list[dict]]:
    """跑一遍入库（不抽样、不限篇数），返回 (stats, 产出行)。"""
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "out.jsonl")
        argv = ["ingest_thesis", "--in", inp, "--out", out, *(["--manifest", manifest] if manifest else []), *extra]
        saved = sys.argv
        sys.argv = argv
        try:
            ingest_thesis.main()
        except SystemExit as e:
            # 一段都没产出也要拿统计对比；其它退出（参数错误等）照常抛出
            if e.code not in (None, 0) and "一条样本都没产出" not in str(e.code):
                raise
        finally:
            sys.argv = saved
        stats_path = os.path.splitext(out)[0] + ".stats.json"
        stats = json.load(open(stats_path, encoding="utf-8")) if os.path.exists(stats_path) else {"per_file": []}
        rows = [json.loads(x) for x in open(out, encoding="utf-8")] if os.path.exists(out) else []
    return stats, rows


def snapshot(stats: dict, rows: list[dict]) -> dict:
    """每篇的期望：跳过原因、入集段数、锚点（均匀挑几段的开头原文）。"""
    by_file: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_file[r["meta"]["file"]].append(r)
    docs = {}
    for st in stats.get("per_file", []):
        rs = by_file.get(st["file"], [])
        step = max(1, len(rs) // ANCHORS_PER_DOC)
        anchors = [r["text"][:ANCHOR_CHARS] for r in rs[::step][:ANCHORS_PER_DOC]]
        docs[st["file"]] = {"skip": st["skip"], "kept": len(rs), "anchors": anchors}
    return docs


def compare(expect: dict, stats: dict, rows: list[dict], tol: float) -> list[str]:
    """对照期望，返回差异列表（空 = 通过）。"""
    diffs: list[str] = []
    now = snapshot(stats, rows)
    by_file: dict[str, list[str]] = defaultdict(list)
    args = argparse.Namespace(warn_ocr_noise=0.5)
    for r in rows:
        by_file[r["meta"]["file"]].append(r["text"])
        _, errors, _ = check_row(r, args)
        # 回归集不填年份等元数据也能跑，只看内容残留
        errors = [e for e in errors if e not in ("meta_missing", "year_after_chatgpt")]
        if errors:
            diffs.append(f"{r['meta']['file']}：残留 {errors} · {r['text'][:40]}")
    for f, exp in expect["docs"].items():
        cur = now.get(f)
        if cur is None:
            diffs.append(f"{f}：本次没有处理（文件缺失或解析失败）")
            continue
        if cur["skip"] != exp["skip"]:
            diffs.append(f"{f}：跳过原因 {exp['skip']} → {cur['skip']}")
            continue
        lo, hi = exp["kept"] * (1 - tol) - 3, exp["kept"] * (1 + tol) + 3
        if not lo <= cur["kept"] <= hi:
            diffs.append(f"{f}：入集段数 {exp['kept']} → {cur['kept']}（容差 ±{tol:.0%}）")
        joined = "\n".join(by_file.get(f, []))
        for a in exp["anchors"]:
            if a not in joined:
                diffs.append(f"{f}：锚点原文不见了「{a}」")
    return diffs


def _selftest() -> None:
    """造两篇 TXT 论文冻结，原样 check 应通过；篡改一条排除规则后 check 应报差异。"""
    import re
    body = "本研究围绕城市交通流量预测问题展开系统分析，结合历史观测数据与多源外部因素构建预测模型，并在多个真实路网上验证了方法的有效性与稳定性。" * 2
    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "thesis")
        os.makedirs(src)
        for k in range(2):
            pages = ["作 者：张 三\n\n指导教师：李四 教授", f"摘 要\n\n第{k}篇摘要。" + body]
            pages += [f"第{c}章 研究内容\n\n" + "\n\n".join(f"第{k}篇第{c}章第{j}段，" + body for j in range(4)) for c in (1, 2)]
            pages += ["参考文献\n\n[1]王五.交通预测[J].交通学报,2019.", "致 谢\n\n感谢导师的悉心指导，感谢同学们的帮助。"]
            with open(os.path.join(src, f"t{k}.txt"), "w", encoding="utf-8") as f:
                f.write("\f".join(pages))
        manifest = os.path.join(d, "m.csv")
        with open(manifest, "w", encoding="utf-8") as f:
            f.write("file,scenario,year,names\nt0.txt,academic_master,2020,\nt1.txt,academic_master,2020,\n")
        stats, rows = run_ingest(src, manifest, [])
        expect = {"ingest_args": [], "tolerance": 0.2, "docs": snapshot(stats, rows)}
        assert all(v["kept"] > 0 and len(v["anchors"]) == ANCHORS_PER_DOC for v in expect["docs"].values()), expect
        assert compare(expect, *run_ingest(src, manifest, []), 0.2) == []
        saved = ingest_thesis.FRONT_MATTER
        ingest_thesis.FRONT_MATTER = re.compile("本研究")   # 模拟一次改坏规则：正文全被当成前置页
        try:
            diffs = compare(expect, *run_ingest(src, manifest, []), 0.2)
        finally:
            ingest_thesis.FRONT_MATTER = saved
        assert diffs and any("跳过原因" in x or "入集段数" in x or "锚点" in x for x in diffs), diffs
    print(f"thesis_regression selftest ok：原样通过，改坏规则后报出 {len(diffs)} 处差异")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cmd", nargs="?", choices=("freeze", "check"))
    p.add_argument("--in", dest="inp", help="回归集论文目录")
    p.add_argument("--manifest", default=None)
    p.add_argument("--expect", help="期望文件 JSON（含原文片段，不进 git）")
    p.add_argument("--tolerance", type=float, default=0.2, help="入集段数允许的相对变化")
    p.add_argument("--ingest-args", default="", help="freeze 时透传给 ingest_thesis 的参数，check 沿用")
    p.add_argument("--selftest", action="store_true")
    args = p.parse_args()
    if args.selftest:
        _selftest()
        return
    if not (args.cmd and args.inp and args.expect):
        p.error("需要 freeze|check、--in、--expect")
    if args.cmd == "freeze":
        extra = args.ingest_args.split()
        stats, rows = run_ingest(args.inp, args.manifest, extra)
        expect = {"ingest_args": extra, "tolerance": args.tolerance, "docs": snapshot(stats, rows)}
        os.makedirs(os.path.dirname(args.expect) or ".", exist_ok=True)
        with open(args.expect, "w", encoding="utf-8") as f:
            json.dump(expect, f, ensure_ascii=False, indent=2)
        kept = sum(1 for v in expect["docs"].values() if not v["skip"])
        print(f"已冻结 {len(expect['docs'])} 篇（入集 {kept} 篇，{len(rows)} 段）→ {args.expect}")
        return
    expect = json.load(open(args.expect, encoding="utf-8"))
    stats, rows = run_ingest(args.inp, args.manifest, expect.get("ingest_args", []))
    diffs = compare(expect, stats, rows, expect.get("tolerance", args.tolerance))
    for x in diffs:
        print("  ✗", x)
    print(f"{'通过' if not diffs else '不通过'}：回归集 {len(expect['docs'])} 篇，差异 {len(diffs)} 处")
    sys.exit(1 if diffs else 0)


if __name__ == "__main__":
    main()
