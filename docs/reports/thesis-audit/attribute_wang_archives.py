"""按来源包归因：王 13 ZIP 是 data 的解压来源，而非独立新数据。

只读：
- 不向 data 写入、不移动任何文件；
- ZIP 内 PDF 以流式方式计算 MD5，不落盘；
- data 侧复用 md5_cache.json，仅对新增的 509 个文件补算 MD5。

输出（thesis-audit）：
- wang_zip_files.csv：13 个 ZIP 的全部内层 PDF（含 MD5、是否已在 data、匹配路径）
- wang_zip_summary.csv：逐 ZIP 的已解压/缺失计数
- wang_missing_files.csv：data 中不存在的文件清单（可直接补解压）
- source_attribution_summary.csv：data 篇数的来源归因与重叠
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


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def decode_zip_name(info: zipfile.ZipInfo) -> str:
    """Windows 中文 ZIP 常把 GBK 文件名按 CP437 解码；这里还原为可读路径。"""
    if info.flag_bits & 0x800:
        return info.filename
    try:
        raw = info.filename.encode("cp437")
    except UnicodeEncodeError:
        return info.filename
    for enc in ("gbk", "gb18030", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return info.filename


def main() -> None:
    # ---------- data 全量 rel -> md5 ----------
    files: dict[str, str] = {}
    for dirpath, _, filenames in os.walk(DATA):
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                p = os.path.join(dirpath, fn)
                files[os.path.relpath(p, DATA)] = p
    cache = json.load(open(os.path.join(AUDIT, "md5_cache.json"), encoding="utf-8"))
    md5 = {r: cache[r] for r in files if r in cache and cache[r]}
    missing_md5 = [r for r in files if r not in md5]
    if missing_md5:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for rel, h in zip(missing_md5, ex.map(lambda r: md5_file(files[r]), missing_md5)):
                md5[rel] = h
    assert len(md5) == len(files) == 3214, len(files)

    hash_to_rels: dict[str, list[str]] = defaultdict(list)
    for rel, h in md5.items():
        hash_to_rels[h].append(rel)
    for h in hash_to_rels:
        hash_to_rels[h].sort()
    data_distinct = set(hash_to_rels)
    assert len(data_distinct) == 1999, len(data_distinct)

    dir_hashes: dict[str, set[str]] = defaultdict(set)
    for rel, h in md5.items():
        dir_hashes[rel.split(os.sep)[0]].add(h)
    s137 = dir_hashes["137硕士"]
    s52 = dir_hashes["硕士_2"]

    # ---------- 王：逐 ZIP 逐文件 MD5 ----------
    file_rows = []
    zip_rows = []
    zip_meta: dict[str, dict] = {}
    all_wang_hashes = set()
    zip_names = sorted(f for f in os.listdir(WANG) if f.lower().endswith(".zip"))
    for fn in zip_names:
        p = os.path.join(WANG, fn)
        entries = 0
        present = 0
        missing = 0
        present_hashes: set[str] = set()
        missing_hashes: set[str] = set()
        digests: list[str] = []
        uncompressed = 0
        with zipfile.ZipFile(p) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".pdf"):
                    continue
                h = hashlib.md5()
                with zf.open(info) as fh:
                    for b in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(b)
                digest = h.hexdigest()
                in_data = digest in hash_to_rels
                matched = hash_to_rels[digest][0] if in_data else ""
                entries += 1
                uncompressed += info.file_size
                all_wang_hashes.add(digest)
                digests.append(digest)
                if in_data:
                    present += 1
                    present_hashes.add(digest)
                else:
                    missing += 1
                    missing_hashes.add(digest)
                file_rows.append({
                    "zip": fn,
                    "inner_path": decode_zip_name(info),
                    "size_bytes": info.file_size,
                    "md5": digest,
                    "in_data": 1 if in_data else 0,
                    "matched_data_path": matched,
                })
        zip_rows.append({
            "zip": fn,
            "entries": entries,
            "present_in_data": present,
            "missing_in_data": missing,
            "distinct_contents": len(present_hashes | missing_hashes),
            "present_distinct": len(present_hashes),
            "missing_distinct": len(missing_hashes),
            "zip_bytes": os.path.getsize(p),
            "uncompressed_bytes": uncompressed,
        })
        zip_meta[fn] = {"present": present_hashes, "missing": missing_hashes, "digests": digests}

    assert len(file_rows) == 1440, len(file_rows)
    assert len(all_wang_hashes) == 1438, len(all_wang_hashes)
    wang_in_data = all_wang_hashes & data_distinct
    wang_outside = all_wang_hashes - data_distinct
    assert len(wang_in_data) == 1339 and len(wang_outside) == 99

    # ---------- 来源归因集合运算 ----------
    other_union = s137 | s52
    overlap = wang_in_data & other_union
    wang_only = wang_in_data - other_union
    other_only = other_union - wang_in_data
    neither = data_distinct - (wang_in_data | other_union)
    data_not_wang = data_distinct - all_wang_hashes
    d137_in_wang = s137 & all_wang_hashes
    d52_in_wang = s52 & all_wang_hashes
    wang_exclusive_all = all_wang_hashes - other_union
    missing_rows = [r for r in file_rows if not r["in_data"]]

    def hash_dist(hashes: set[str]) -> tuple[Counter, Counter]:
        d_dist: Counter = Counter()
        d_files: Counter = Counter()
        for h in hashes:
            rels = hash_to_rels.get(h, [])
            for d in {r.split(os.sep)[0] for r in rels}:
                d_dist[d] += 1
            for r in rels:
                d_files[r.split(os.sep)[0]] += 1
        return d_dist, d_files

    other_dist, other_files = hash_dist(other_only)
    overlap_dist, overlap_files = hash_dist(overlap)
    wang_dist, wang_files = hash_dist(wang_only)
    overlap_data_files = sum(len(hash_to_rels[h]) for h in overlap)
    overlap_wang_entries = sum(1 for r in file_rows if r["md5"] in overlap)

    for r in zip_rows:
        z = zip_meta[r["zip"]]
        r["overlap_with_other_distinct"] = len((z["present"] | z["missing"]) & overlap)
        r["overlap_with_other_files"] = sum(1 for h in z["digests"] if h in overlap)

    # ---------- 输出：逐文件 / 逐 ZIP / 缺失清单 ----------
    with open(os.path.join(AUDIT, "wang_zip_files.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(file_rows[0].keys()))
        w.writeheader(); w.writerows(file_rows)
    with open(os.path.join(AUDIT, "wang_zip_summary.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(zip_rows[0].keys()))
        w.writeheader(); w.writerows(zip_rows)
    with open(os.path.join(AUDIT, "wang_missing_files.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["zip", "inner_path", "size_bytes", "md5"])
        w.writeheader(); w.writerows({k: r[k] for k in ("zip", "inner_path", "size_bytes", "md5")} for r in missing_rows)

    breakdown = []
    for cat, dist, fcount in (
        ("other_exclusive", other_dist, other_files),
        ("overlap", overlap_dist, overlap_files),
        ("wang_exclusive_in_data", wang_dist, wang_files),
    ):
        for d in sorted(dist):
            breakdown.append({"category": cat, "dir": d, "distinct_contents": dist[d], "files": fcount[d]})
    breakdown.append({"category": "wang_exclusive_missing", "dir": "(data 中不存在)",
                      "distinct_contents": len(wang_outside), "files": len(missing_rows)})
    with open(os.path.join(AUDIT, "attribution_breakdown_by_dir.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["category", "dir", "distinct_contents", "files"])
        w.writeheader(); w.writerows(breakdown)

    metrics = [
        ("data_files", len(files), "data 当前文件数"),
        ("data_distinct", len(data_distinct), "data 按 MD5 去重篇数"),
        ("wang_zip_count", len(zip_names), "王的 ZIP 数"),
        ("wang_entries", len(file_rows), "王内层 PDF 数"),
        ("wang_distinct", len(all_wang_hashes), "王按 MD5 去重篇数"),
        ("wang_in_data_distinct", len(wang_in_data), "王的内容已在 data 中的篇数"),
        ("wang_outside_data_distinct", len(wang_outside), "王有、data 无的篇数"),
        ("wang_missing_files", len(missing_rows), "王有、data 无的文件条数"),
        ("data_from_wang_distinct", len(wang_in_data), "data 中可由王解释的篇数"),
        ("data_not_from_wang_distinct", len(data_not_wang), "data 中王未覆盖的篇数（扣除法：另一个人）"),
        ("dir_137_distinct", len(s137), "137硕士 内容篇数"),
        ("dir_137_in_wang", len(d137_in_wang), "137硕士 中同时存在于王的篇数"),
        ("dir_137_not_in_wang", len(s137 - all_wang_hashes), "137硕士 中王未覆盖的篇数"),
        ("dir_master2_distinct", len(s52), "硕士_2 内容篇数"),
        ("dir_master2_in_wang", len(d52_in_wang), "硕士_2 中同时存在于王的篇数"),
        ("dir_master2_not_in_wang", len(s52 - all_wang_hashes), "硕士_2 中王未覆盖的篇数"),
        ("other_union_distinct", len(other_union), "137硕士 ∪ 硕士_2 内容篇数"),
        ("overlap_wang_other_distinct", len(overlap), "两人内容重叠篇数"),
        ("overlap_wang_other_data_files", overlap_data_files, "重叠内容在 data 的文件数"),
        ("overlap_wang_other_wang_entries", overlap_wang_entries, "重叠内容在王的 ZIP 文件数"),
        ("data_wang_only_distinct", len(wang_only), "data 中仅王覆盖的篇数"),
        ("data_other_only_distinct", len(other_only), "data 中仅其他来源覆盖的篇数"),
        ("data_neither_distinct", len(neither), "data 中两边都未覆盖的篇数"),
        ("wang_exclusive_all", len(wang_exclusive_all), "王相对另一人的唯一篇数（含未解压）"),
        ("wang_exclusive_in_data", len(wang_only), "王唯一且已在 data 的篇数"),
        ("wang_exclusive_missing", len(wang_outside), "王唯一且未解压的篇数"),
        ("other_exclusive_distinct", len(other_only), "另一人净唯一篇数（排除王后）"),
        ("data_not_wang_137", len(data_not_wang & s137), "data 中非王且属于137硕士的篇数"),
        ("data_not_wang_master2", len(data_not_wang & s52), "data 中非王且属于硕士_2的篇数"),
        ("data_not_wang_union", len(data_not_wang & other_union), "data 中非王但属于137/硕士_2的篇数"),
        ("data_not_wang_neither", len(data_not_wang - other_union), "data 中非王且不属于137/硕士_2的篇数"),
    ]
    with open(os.path.join(AUDIT, "source_attribution_summary.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metric", "value", "note"])
        w.writerows(metrics)

    print("zip_summary:")
    for r in zip_rows:
        print(r)
    print("missing_rows", len(missing_rows), "missing_distinct", len({r['md5'] for r in missing_rows}))
    print("other_exclusive_dirs", other_dist.most_common())
    print("overlap_dirs", overlap_dist.most_common())
    print("attribution:")
    for m in metrics:
        print(m)


if __name__ == "__main__":
    main()
