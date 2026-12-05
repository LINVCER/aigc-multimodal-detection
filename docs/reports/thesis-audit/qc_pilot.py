"""试点入库 QC：按 ingest guide §6 检查 stats + 全量 PII 扫描 + 30 段抽查。"""
from __future__ import annotations

import json
import random
import re
from collections import Counter

JSONL = r"e:\dachaung\aigc-multimodal-detection\ml\datasets\text\raw\custom\_quarantine\thesis_pilot_FAILED_QC.jsonl"
STATS = r"e:\dachaung\aigc-multimodal-detection\ml\datasets\text\raw\custom\_quarantine\thesis_pilot_FAILED_QC.stats.json"
OUT_JSON = r"e:\dachaung\2026-11-28\thesis-audit\pilot_qc_report.json"
OUT_TXT = r"e:\dachaung\2026-11-28\thesis-audit\pilot_30_samples.txt"

PATTERNS = {
    "phone": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "email": re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"),
    "id_card": re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    "student_id": re.compile(r"(学号|学\s*号)\s*[:：]?\s*\d{6,}"),
    "declaration": re.compile(r"(本人郑重声明|学位论文作者|版权使用授权|独创性声明|原创性声明|本学位论文作者完全了解)"),
    "acknowledgement": re.compile(r"(致\s*谢|感\s*谢|指导教师|导\s*师|答辩委员会|作者签名|攻读学位期间)"),
}
CHAPTER = re.compile(r"第[一二三四五六七八九十百]+章")


def main() -> None:
    rows = [json.loads(l) for l in open(JSONL, encoding="utf-8") if l.strip()]
    stats = json.load(open(STATS, encoding="utf-8"))
    per_file = stats.get("per_file", [])

    pii = {k: [] for k in PATTERNS}
    for r in rows:
        for name, pat in PATTERNS.items():
            m = pat.search(r["text"])
            if m:
                pii[name].append({
                    "doc_id": r["doc_id"], "file": r["meta"].get("file"),
                    "section": r["meta"].get("section"), "match": m.group(0),
                    "text": r["text"][:400],
                })

    anomalies = []
    for x in per_file:
        paras = x.get("paragraphs") or 0
        excl = sum((x.get("excluded") or {}).values())
        ratio = excl / paras if paras else 0
        if ratio >= 0.9:
            anomalies.append({
                "file": x.get("file"), "paragraphs": paras, "kept": x.get("kept"),
                "body": x.get("body"), "excluded_total": excl, "excluded_ratio": round(ratio, 3),
                "top_reason": sorted((x.get("excluded") or {}).items(), key=lambda kv: -kv[1])[:3],
            })

    merge = []
    for r in rows:
        n = len(CHAPTER.findall(r["text"]))
        if n >= 2:
            merge.append({"doc_id": r["doc_id"], "file": r["meta"].get("file"),
                          "section": r["meta"].get("section"), "n_chapters": n,
                          "text": r["text"][:300]})

    random.seed(42)
    samples = random.sample(rows, 30)
    with open(OUT_TXT, "w", encoding="utf-8") as f:
        for i, r in enumerate(samples, 1):
            f.write(f"[{i}] {r['doc_id']} | {r['meta'].get('section')} | {r['meta'].get('file')}\n")
            f.write(r["text"][:300].replace("\n", " ") + "\n\n")

    kept0 = [x.get("file") for x in per_file if (x.get("kept") or 0) == 0]
    sections = stats.get("by_section", {})
    meaningful_sections = {k: v for k, v in sections.items() if v > 0}
    stats_checks = {
        "files_25": stats.get("files") == 25,
        "skipped_year_0": stats.get("skipped_year") == 0,
        "skipped_no_year_0": stats.get("skipped_no_year") == 0,
        "samples_238": stats.get("samples") == 238,
        "no_kept0": len(kept0) == 0,
        "section_variety": len(meaningful_sections) >= 4 and any(k in meaningful_sections for k in ("方法", "实验", "结果", "结论")),
    }
    blocking = []
    if pii["declaration"]:
        blocking.append(f"原创性声明/授权书泄漏 {len(pii['declaration'])} 段")
    if pii["acknowledgement"]:
        blocking.append(f"致谢/导师等泄漏 {len(pii['acknowledgement'])} 段")
    if pii["student_id"] or pii["id_card"] or pii["phone"] or pii["email"]:
        blocking.append("发现手机/邮箱/证件/学号等直接 PII")
    if kept0:
        blocking.append(f"{len(kept0)} 篇 kept=0")

    report = {
        "verdict": "fail" if blocking else "pass",
        "blocking_reasons": blocking,
        "stats": stats,
        "stats_checks": stats_checks,
        "pii_counts": {k: len(v) for k, v in pii.items()},
        "pii_hits": pii,
        "high_exclusion_anomalies": anomalies,
        "chapter_merge_flags": merge,
        "kept0_files": kept0,
        "samples_30_file": OUT_TXT,
        "recommendations": [
            "把“本人郑重声明/本学位论文作者完全了解/版权使用授权”加入前置页排除规则。",
            "对致谢段增加正文黑名单（感谢/致谢/导师/老师/所长等），并修正致谢标题漏检。",
            "manifest.names 为空，无法按人名打码；需补齐作者/导师姓名或增加姓名检测后再跑。",
            "复核“致谢/参考文献”标题误触发：我国中小学… 1,396 段被判致谢、软土… 1,241 段被判参考文献，均只入集 3–5 段。",
        ],
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(json.dumps({k: report[k] for k in ("verdict", "blocking_reasons", "stats_checks", "pii_counts")},
                     ensure_ascii=False, indent=2))
    print("high_exclusion", json.dumps(anomalies, ensure_ascii=False, indent=2))
    print("chapter_merge", len(merge))


if __name__ == "__main__":
    main()
