"""为 ingest_thesis 准备试点与全量输入目录（硬链接，不复制、不改动 data）。

- 只使用 manifest.csv 内的 433 篇安全子集；
- 每个 basename 若在 data 中有多份副本，先核对 MD5；若内容不一致则中止；
- 试点 25 篇（硕士 15 / 博士 10），优先可读、年份分散、内容不重复；
- 全量 433 篇全部硬链接；ingest 只读，不修改源文件。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import shutil
from collections import Counter, defaultdict

import pymupdf

DATA = r"E:\大创论文\data"
REPO = r"E:\dachaung\aigc-multimodal-detection"
MANIFEST = os.path.join(REPO, "ml", "datasets", "text", "raw", "thesis", "manifest.csv")
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
BASE = r"e:\dachaung\2026-12-05\thesis-ingest"
PILOT = os.path.join(BASE, "pilot_input")
FULL = os.path.join(BASE, "full_input")


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def readable(path: str) -> bool:
    try:
        doc = pymupdf.open(path)
        try:
            chars = sum(len(doc[i].get_text("text")) for i in range(min(2, doc.page_count)))
        finally:
            doc.close()
        return chars >= 200
    except Exception:
        return False


def link_or_copy(src: str, dst: str) -> str:
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError:
        shutil.copy2(src, dst)
        return "copy"


def main() -> None:
    rows = list(csv.DictReader(open(MANIFEST, encoding="utf-8-sig")))
    assert len(rows) == 433
    assert len({r["file"] for r in rows}) == 433, "manifest basename 不唯一"
    assert all(int(r["year"]) <= 2022 for r in rows if r["year"])
    os.makedirs(BASE, exist_ok=True)

    by_name = defaultdict(list)
    for dp, _, fs in os.walk(DATA):
        for f in fs:
            if f.lower().endswith(".pdf"):
                by_name[f].append(os.path.join(dp, f))

    cache = json.load(open(os.path.join(AUDIT, "md5_cache.json"), encoding="utf-8"))
    chosen = []
    conflicts = []
    for r in rows:
        paths = by_name.get(r["file"], [])
        if not paths:
            conflicts.append({"file": r["file"], "reason": "missing", "paths": "", "md5s": "", "sizes": ""})
            continue
        paths.sort()
        hashes = {}
        for p in paths:
            rel = os.path.relpath(p, DATA)
            hashes[p] = cache.get(rel) or md5_file(p)
        if len(set(hashes.values())) > 1:
            conflicts.append({
                "file": r["file"], "reason": "content_conflict",
                "paths": " | ".join(paths),
                "md5s": " | ".join(hashes[p] for p in paths),
                "sizes": " | ".join(str(os.path.getsize(p)) for p in paths),
            })
            continue
        p = min(paths, key=lambda x: (len(x), x))
        chosen.append({
            "file": r["file"], "scenario": r["scenario"], "year": r["year"],
            "md5": hashes[p], "path": p, "copies": len(paths),
            "readable": readable(p),
        })
    if conflicts:
        with open(os.path.join(BASE, "ingest_conflicts.csv"), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=["file", "reason", "paths", "md5s", "sizes"])
            w.writeheader(); w.writerows(conflicts)
        print("CONFLICTS", len(conflicts))
        for c in conflicts:
            print(c)

    print("chosen", len(chosen), "readable", sum(1 for x in chosen if x["readable"]))
    print("scenario", Counter(x["scenario"] for x in chosen))

    # 试点：15 硕士 + 10 博士，年份轮转抽样，内容不重复
    rng = random.Random(42)
    selected = []
    used_md5 = set()
    for scenario, k in (("academic_master", 15), ("academic_phd", 10)):
        pool = [x for x in chosen if x["scenario"] == scenario and x["readable"] and x["md5"] not in used_md5]
        by_year = defaultdict(list)
        for x in pool:
            by_year[x["year"]].append(x)
        years = sorted(by_year)
        picked = []
        while len(picked) < k:
            progressed = False
            for y in years:
                if len(picked) >= k:
                    break
                cand = [x for x in by_year[y] if x["md5"] not in used_md5]
                if not cand:
                    continue
                x = rng.choice(cand)
                picked.append(x); used_md5.add(x["md5"]); progressed = True
            if not progressed:
                break
        if len(picked) < k:
            raise SystemExit(f"{scenario} 可读候选不足：{len(picked)} < {k}")
        selected.extend(picked)
    assert len(selected) == 25

    for d in (PILOT, FULL):
        if os.path.exists(d):
            raise SystemExit(f"输入目录已存在，先人工检查：{d}")
        os.makedirs(d)

    mode = Counter()
    for x in chosen:
        dst = os.path.join(FULL, x["file"])
        mode[link_or_copy(x["path"], dst)] += 1
    for x in selected:
        dst = os.path.join(PILOT, x["file"])
        mode[link_or_copy(x["path"], dst)] += 1

    with open(os.path.join(BASE, "pilot_selection.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(selected[0].keys()))
        w.writeheader(); w.writerows(selected)
    with open(os.path.join(BASE, "full_selection.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(chosen[0].keys()))
        w.writeheader(); w.writerows(chosen)

    print("pilot", len(selected), Counter(x["scenario"] for x in selected),
          "years", sorted(Counter(x["year"] for x in selected).items()))
    print("full", len(chosen), "link_mode", dict(mode))
    print("pilot_dir", PILOT)
    print("full_dir", FULL)


if __name__ == "__main__":
    main()
