"""按来源分账：王（13 ZIP，未并入） vs data（各顶层目录）的贡献表。

只读：不改动/不移动任何 PDF。MD5 口径与 duplicate_groups.csv 一致。
王 的 PDF 只在内存中流式计算 MD5，不落盘、不解压到磁盘。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import zipfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

DATA = r"E:\大创论文\data"
WANG = r"E:\大创论文\王"
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
OUT_CONTRIB = os.path.join(AUDIT, "source_contribution.csv")
OUT_DIRS = os.path.join(AUDIT, "data_dirs_detail.csv")


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def dir_batch(d: str) -> str:
    if d == "137硕士":
        return "137硕士批次"
    if d == "硕士_2":
        return "硕士_2新增批次"
    return "E原始14目录"


def main() -> None:
    # ---------- data 全量 rel -> md5 ----------
    files: dict[str, dict] = {}
    for dirpath, _, filenames in os.walk(DATA):
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                p = os.path.join(dirpath, fn)
                try:
                    files[os.path.relpath(p, DATA)] = {"path": p, "size": os.path.getsize(p)}
                except OSError:
                    pass
    cache = json.load(open(os.path.join(AUDIT, "md5_cache.json"), encoding="utf-8"))
    md5: dict[str, str] = {r: cache[r] for r in files if r in cache and cache[r]}
    missing = [r for r in files if r not in md5]
    if missing:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for rel, h in zip(missing, ex.map(lambda r: md5_file(files[r]["path"]), missing)):
                md5[rel] = h
    assert len(md5) == len(files), (len(md5), len(files))

    by_md5: dict[str, list[str]] = defaultdict(list)
    for rel, h in md5.items():
        by_md5[h].append(rel)
    distinct = len(by_md5)
    redundant = len(files) - distinct
    dup_summary = json.load(open(os.path.join(AUDIT, "duplicate_groups_summary.json"), encoding="utf-8"))
    assert distinct == dup_summary["distinct_contents"] == 1999, distinct
    assert redundant == dup_summary["redundant_copies"] == 1215, redundant
    assert sum(1 for rels in by_md5.values() if len(rels) > 1) == dup_summary["duplicate_groups"] == 1064

    # ---------- data 各目录明细 ----------
    dir_files: Counter = Counter()
    dir_hashes: dict[str, set[str]] = defaultdict(set)
    hash_dirs: dict[str, set[str]] = defaultdict(set)
    for rel, h in md5.items():
        d = rel.split(os.sep)[0]
        dir_files[d] += 1
        dir_hashes[d].add(h)
        hash_dirs[h].add(d)

    rows = []
    for d in sorted(dir_files, key=lambda x: (dir_batch(x) != "E原始14目录", dir_batch(x), x)):
        hashes = dir_hashes[d]
        unique = sum(1 for h in hashes if hash_dirs[h] == {d})
        rows.append({
            "dir": d,
            "batch": dir_batch(d),
            "files": dir_files[d],
            "distinct_contents": len(hashes),
            "duplicate_files_within_dir": dir_files[d] - len(hashes),
            "unique_to_dir": unique,
            "shared_with_other_dirs": len(hashes) - unique,
        })
    with open(OUT_DIRS, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)

    # ---------- 王：13 个 ZIP，流式 MD5 ----------
    wang_files = 0
    wang_uncompressed = 0
    wang_compressed = 0
    wang_hashes: list[str] = []
    zip_count = 0
    for fn in sorted(f for f in os.listdir(WANG) if f.lower().endswith(".zip")):
        p = os.path.join(WANG, fn)
        wang_compressed += os.path.getsize(p)
        zip_count += 1
        with zipfile.ZipFile(p) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".pdf"):
                    continue
                h = hashlib.md5()
                with zf.open(info) as fh:
                    for b in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(b)
                wang_files += 1
                wang_uncompressed += info.file_size
                wang_hashes.append(h.hexdigest())
    wang_distinct = set(wang_hashes)
    data_distinct = set(by_md5)
    overlap = wang_distinct & data_distinct
    wang_new = wang_distinct - data_distinct
    data_new = data_distinct - wang_distinct

    assert wang_files == 1440 and len(wang_distinct) == 1438
    assert len(overlap) == 1339 and len(wang_new) == 99

    union = len(data_distinct | wang_distinct)
    contrib = [
        {"source": "王", "units": zip_count, "files": wang_files,
         "distinct_contents": len(wang_distinct),
         "redundant_files": wang_files - len(wang_distinct),
         "overlap_distinct_with_other": len(overlap),
         "net_new_unique": len(wang_new)},
        {"source": "data", "units": len(dir_files), "files": len(files),
         "distinct_contents": len(data_distinct),
         "redundant_files": len(files) - len(data_distinct),
         "overlap_distinct_with_other": len(overlap),
         "net_new_unique": len(data_new)},
        {"source": "合并后(union)", "units": zip_count + len(dir_files), "files": wang_files + len(files),
         "distinct_contents": union,
         "redundant_files": wang_files + len(files) - union,
         "overlap_distinct_with_other": "",
         "net_new_unique": ""},
    ]
    with open(OUT_CONTRIB, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(contrib[0].keys()))
        w.writeheader()
        w.writerows(contrib)

    print(json.dumps({
        "data_files": len(files), "data_dirs": len(dir_files),
        "data_distinct": len(data_distinct), "data_redundant": len(files) - len(data_distinct),
        "wang_zips": zip_count, "wang_files": wang_files,
        "wang_bytes_compressed": wang_compressed, "wang_bytes_uncompressed": wang_uncompressed,
        "wang_distinct": len(wang_distinct), "wang_internal_dups": wang_files - len(wang_distinct),
        "overlap": len(overlap), "wang_new": len(wang_new), "data_new": len(data_new),
        "union_distinct": union,
    }, ensure_ascii=False, indent=2))
    print("dirs:")
    for r in rows:
        print(r)


if __name__ == "__main__":
    main()
