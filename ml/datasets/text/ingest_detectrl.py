"""
DetectRL-ZH（NLPCC 2025 Shared Task 1）→ 统一 JSONL schema
==========================================================

数据来源：https://github.com/NLP2CT/NLPCC-2025-Task1 的 data/ 目录
    train.json            32,400 条：ASAP(评论) / CNewSum(新闻) / CSL(学术摘要) × {human, gpt4o, glm, qwen}
    dev.json               2,800 条：只有 text / label，官方规定只用于调参
    test_with_label.json  11,000 条：STORAL 创意写作，AI 文本由 DeepSeek-V3 生成（跨领域 + 跨生成器）

⚠️ 许可：DATASETS.md §5 把 DetectRL 列为「研究用」。用本数据训练的 checkpoint 只用于课程 / 研究实验，
   **不得登记进 VERSIONS.md 或部署到推理服务**；课程配置统一以 `course-` 作为版本前缀以示区分。

产出（--out，默认 ml/datasets/text/data/detectrl）::

    train.jsonl / val.jsonl
    evalsets/eval_normal.jsonl      id 1-4000      Normal
    evalsets/eval_attack.jsonl      id 4001-7000   AI 样本 augment 依次为 mixcase / backtranslate / homoglyph
    evalsets/eval_len64.jsonl       id 7001-8000   （同理 len128 / len256 / len512）
    summary.json

eval_attack 里人类样本 augment=none，eval.py 的 by_augment 分组会直接给出三种攻击各自的召回。

用法::

    git clone --depth 1 https://github.com/NLP2CT/NLPCC-2025-Task1 /tmp/nlpcc
    python -m ml.datasets.text.ingest_detectrl --src /tmp/nlpcc/data
"""
from __future__ import annotations

import argparse
import json
import logging
import os
from collections import Counter

from ml.datasets.text.schema import TextSample, write_jsonl

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("ingest_detectrl")

ORIGIN = "detectrl"

# 训练集 source 字段 → 业务场景（弱映射，只用于分组统计，课程配置不按场景配比采样）
SCENARIO_BY_SOURCE = {
    "asap": "self_media",        # 大众点评式商品 / 餐饮评论
    "cnewsum": "other",          # 新闻
    "csl": "academic_master",    # 学术摘要
}

# 测试集 id 分段（见官方 README「测试数据」一节）：(起, 止, 评测集名, AI 样本的 augment, 长度档)
TEST_SEGMENTS = (
    (1, 4000, "normal", "none", None),
    (4001, 5000, "attack", "mixcase", None),
    (5001, 6000, "attack", "backtranslate", None),
    (6001, 7000, "attack", "homoglyph", None),
    (7001, 8000, "len64", "none", 64),
    (8001, 9000, "len128", "none", 128),
    (9001, 10000, "len256", "none", 256),
    (10001, 11000, "len512", "none", 512),
)


def _load_json(path: str) -> list[dict]:
    """
    读取官方 json（整体数组；兼容逐行 jsonl）
    @param path 文件路径
    @return 记录列表
    """
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = [json.loads(line) for line in raw.splitlines() if line.strip()]
    if not isinstance(data, list):
        raise ValueError(f"{path} 不是 list 结构")
    return data


def convert_train(rows: list[dict]) -> list[TextSample]:
    """
    转换训练集：model 字段归一为生成器家族（gpt4o→gpt），source 字段映射为业务场景
    @param rows 官方 train.json 记录
    @return 统一 schema 样本
    """
    out = []
    for r in rows:
        label = int(r["label"])
        src = str(r.get("source", "")).lower()
        out.append(TextSample(
            text=r["text"].strip(), label=label,
            scenario=SCENARIO_BY_SOURCE.get(src, "other"),
            source="human" if label == 0 else str(r.get("model", "other")),
            origin=ORIGIN, split="train",
            meta={"domain": src, "model": r.get("model")},
        ))
    return out


def convert_dev(rows: list[dict]) -> list[TextSample]:
    """
    转换开发集：官方只给 text / label，生成器未知记为 other
    @param rows 官方 dev.json 记录
    @return 统一 schema 样本
    """
    return [
        TextSample(text=r["text"].strip(), label=int(r["label"]),
                   source="human" if int(r["label"]) == 0 else "other", origin=ORIGIN, split="val")
        for r in rows
    ]


def convert_test(rows: list[dict]) -> dict[str, list[TextSample]]:
    """
    按 id 分段把测试集拆成多套评测集；AI 文本生成器统一为 deepseek（DeepSeek-V3）
    @param rows 官方 test_with_label.json 记录（含 id）
    @return {评测集名: 样本列表}
    """
    sets: dict[str, list[TextSample]] = {}
    unmatched = 0
    for r in rows:
        rid, label = int(r["id"]), int(r["label"])
        seg = next((s for s in TEST_SEGMENTS if s[0] <= rid <= s[1]), None)
        if seg is None:
            unmatched += 1
            continue
        _, _, name, ai_augment, length = seg
        meta = {"id": rid, "domain": "storal"}
        if length:
            meta["length_bucket"] = length
        sets.setdefault(name, []).append(TextSample(
            text=r["text"].strip(), label=label, scenario="other",
            source="human" if label == 0 else "deepseek",
            augment=ai_augment if label == 1 else "none",
            origin=ORIGIN, split=f"eval_{name}", meta=meta,
        ))
    if unmatched:
        log.warning("有 %d 条测试样本 id 不在已知分段内，已跳过", unmatched)
    return sets


def _stats(samples: list[TextSample]) -> dict:
    """
    统计样本数、标签、来源、增强类型分布
    @param samples 样本列表
    @return 统计字典
    """
    return {
        "n": len(samples),
        "ai": sum(s.label for s in samples),
        "human": sum(1 - s.label for s in samples),
        "source": dict(Counter(s.source for s in samples)),
        "augment": dict(Counter(s.augment for s in samples)),
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--src", required=True, help="NLPCC-2025-Task1 仓库的 data/ 目录")
    p.add_argument("--out", default="ml/datasets/text/data/detectrl")
    args = p.parse_args()

    os.makedirs(os.path.join(args.out, "evalsets"), exist_ok=True)
    summary: dict[str, dict] = {}

    train = convert_train(_load_json(os.path.join(args.src, "train.json")))
    write_jsonl(os.path.join(args.out, "train.jsonl"), train)
    summary["train"] = _stats(train)

    val = convert_dev(_load_json(os.path.join(args.src, "dev.json")))
    write_jsonl(os.path.join(args.out, "val.jsonl"), val)
    summary["val"] = _stats(val)

    test_path = os.path.join(args.src, "test_with_label.json")
    if not os.path.exists(test_path):
        raise SystemExit(f"缺少 {test_path}（官方带标签测试集）")
    for name, rows in convert_test(_load_json(test_path)).items():
        write_jsonl(os.path.join(args.out, "evalsets", f"eval_{name}.jsonl"), rows)
        summary[f"eval_{name}"] = _stats(rows)

    for k, v in summary.items():
        log.info("%-14s n=%-6d ai=%-6d human=%-6d augment=%s", k, v["n"], v["ai"], v["human"], v["augment"])
    with open(os.path.join(args.out, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    log.info("done → %s", args.out)


if __name__ == "__main__":
    main()
