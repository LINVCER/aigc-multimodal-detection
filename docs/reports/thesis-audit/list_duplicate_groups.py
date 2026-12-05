"""列出 E:\\大创论文\\data 的全部重复内容组（只读）。

输出：
- duplicate_groups.csv：组号、MD5、大小、文件数、canonical、副本路径、来源目录统计
- duplicate_groups_summary.json：总数校验与重复来源汇总

canonical 规则：优先保留既有 2,705 文件（md5_cache 中的 rel），其次可读 → 字符数多者优先
→ 路径层级浅 → 路径短 → 字典序。这样新增批次（硕士_2）的副本会被标为重复来源。
同内容副本共享可读性；仅对没有历史审计的新内容解析。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import pymupdf

ROOT = r"E:\大创论文\data"
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
OUT_CSV = os.path.join(AUDIT, "duplicate_groups.csv")
OUT_JSON = os.path.join(AUDIT, "duplicate_groups_summary.json")


def md5_job(item: tuple[str, str]) -> tuple[str, str]:
    rel, path = item
    h = hashlib.md5()
    try:
        with open(path, "rb") as fh:
            for b in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(b)
        return rel, h.hexdigest()
    except OSError as e:
        return rel, f"ERR:{e}"


def audit_job(item: tuple[str, str]) -> tuple[str, dict]:
    rel, path = item
    try:
        doc = pymupdf.open(path)
        try:
            chars = sum(len(doc[i].get_text("text")) for i in range(doc.page_count))
            return rel, {"ok": True, "chars": chars, "pages": doc.page_count}
        finally:
            doc.close()
    except Exception as e:
        return rel, {"ok": False, "chars": 0, "pages": None, "error": str(e)}


def load_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def main() -> None:
    t0 = time.time()

    files: dict[str, dict] = {}
    for dirpath, _, filenames in os.walk(ROOT):
        for fn in filenames:
            if not fn.lower().endswith(".pdf"):
                continue
            p = os.path.join(dirpath, fn)
            try:
                st = os.stat(p)
            except OSError:
                continue
            files[os.path.relpath(p, ROOT)] = {"path": p, "size": st.st_size}
    prev_md5 = json.load(open(os.path.join(AUDIT, "md5_cache.json"), encoding="utf-8"))
    print(f"[1/4] 文件 {len(files)}（既有 {sum(1 for r in files if r in prev_md5)}，新增 {sum(1 for r in files if r not in prev_md5)}）", flush=True)

    # ---------- MD5 ----------
    md5: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (rel, h) in enumerate(ex.map(md5_job, [(r, v["path"]) for r, v in files.items()]), 1):
            md5[rel] = h
            if i % 500 == 0:
                print(f"    md5 {i}/{len(files)}  {time.time()-t0:.0f}s", flush=True)
    bad = [r for r, h in md5.items() if not h or h.startswith("ERR")]
    print(f"[2/4] MD5 完成，失败 {len(bad)}", flush=True)

    by_md5: dict[str, list[str]] = defaultdict(list)
    for rel, h in md5.items():
        if h and not h.startswith("ERR"):
            by_md5[h].append(rel)
    for h in by_md5:
        by_md5[h].sort()

    # ---------- 历史审计元数据（同内容共享） ----------
    meta: dict[str, dict] = {}
    for r in load_jsonl(os.path.join(AUDIT, "pdf_audit.jsonl")):
        h = md5.get(r["rel"])
        if h:
            meta.setdefault(h, {"ok": r.get("ok"), "chars": r.get("chars"), "pages": r.get("pages")})
    m137 = json.load(open(os.path.join(AUDIT, "m137_audit.json"), encoding="utf-8"))
    for r in m137.get("files", []):
        h = md5.get(os.path.join("137硕士", r["rel"]))
        a = r.get("audit") or {}
        if h:
            meta.setdefault(h, {"ok": a.get("ok"), "chars": a.get("chars"), "pages": a.get("pages")})

    need = []
    for h, rels in by_md5.items():
        if h not in meta:
            rel = min(rels, key=lambda x: (x.count(os.sep), len(x), x))
            need.append((rel, files[rel]["path"]))
    print(f"[3/4] 无历史审计、需解析的新内容 {len(need)}", flush=True)
    if need:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for i, (rel, m) in enumerate(ex.map(audit_job, need), 1):
                meta[md5[rel]] = m
                if i % 50 == 0:
                    print(f"    parse {i}/{len(need)}  {time.time()-t0:.0f}s", flush=True)

    def rank(rel: str, h: str):
        m = meta.get(h, {})
        readable = 1 if (m.get("ok") and (m.get("chars") or 0) > 0) else 0
        is_new = 0 if rel in prev_md5 else 1
        return (-readable, -(m.get("chars") or 0), is_new, rel.count(os.sep), len(rel), rel)

    # ---------- 分组输出 ----------
    groups = []
    dup_by_dir: Counter = Counter()
    canonical_by_dir: Counter = Counter()
    cross: Counter = Counter()
    primary_dist: Counter = Counter()
    for h, rels in by_md5.items():
        if len(rels) < 2:
            continue
        rels_sorted = sorted(rels, key=lambda r: rank(r, h))
        canonical = rels_sorted[0]
        dups = rels_sorted[1:]
        cdir = canonical.split(os.sep)[0]
        ddirs = [r.split(os.sep)[0] for r in dups]
        dcount = Counter(ddirs)
        primary = sorted(dcount.items(), key=lambda kv: (-kv[1], kv[0]))[0]
        groups.append({
            "md5": h,
            "size": files[canonical]["size"],
            "n_files": len(rels),
            "canonical": canonical,
            "canonical_dir": cdir,
            "duplicate_count": len(dups),
            "duplicates": dups,
            "dup_dirs": dcount,
            "primary_dup_source": primary[0],
            "primary_dup_count": primary[1],
            "source_dirs": Counter(r.split(os.sep)[0] for r in rels),
        })
        for r in dups:
            dup_by_dir[r.split(os.sep)[0]] += 1
            cross[(cdir, r.split(os.sep)[0])] += 1
        canonical_by_dir[cdir] += 1
        primary_dist[primary[0]] += 1

    groups.sort(key=lambda g: (-g["duplicate_count"], g["md5"]))
    with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["group_no", "md5", "size_bytes", "n_files", "canonical_path",
                    "duplicate_count", "duplicate_paths", "source_dirs",
                    "primary_dup_source", "primary_dup_count"])
        for i, g in enumerate(groups, 1):
            w.writerow([
                i, g["md5"], g["size"], g["n_files"], g["canonical"],
                g["duplicate_count"], " | ".join(g["duplicates"]),
                "; ".join(f"{d}({c})" for d, c in sorted(g["source_dirs"].items(), key=lambda kv: (-kv[1], kv[0]))),
                g["primary_dup_source"], g["primary_dup_count"],
            ])

    total_files = len(files)
    distinct = len(by_md5)
    redundant = total_files - distinct
    singleton_contents = distinct - len(groups)
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": ROOT,
        "total_files": total_files,
        "distinct_contents": distinct,
        "redundant_copies": redundant,
        "duplicate_groups": len(groups),
        "singleton_contents": singleton_contents,
        "files_in_duplicate_groups": sum(g["n_files"] for g in groups),
        "sum_group_files": sum(g["n_files"] for g in groups),
        "sum_group_duplicates": sum(g["duplicate_count"] for g in groups),
        "check_expected": {
            "distinct_1999": distinct == 1999,
            "redundant_1215": redundant == 1215,
            "sum_files_3214": sum(g["n_files"] for g in groups) + singleton_contents == total_files,
        },
        "duplicate_files_by_dir": dict(dup_by_dir.most_common()),
        "canonical_by_dir": dict(canonical_by_dir.most_common()),
        "groups_by_primary_dup_source": dict(primary_dist.most_common()),
        "top_cross_dir_patterns": [
            {"canonical_dir": c, "duplicate_dir": d, "files": n}
            for (c, d), n in cross.most_common(20)
        ],
        "largest_groups": [
            {"md5": g["md5"], "n_files": g["n_files"], "canonical": g["canonical"],
             "primary_dup_source": g["primary_dup_source"],
             "source_dirs": dict(g["source_dirs"].most_common())}
            for g in groups[:10]
        ],
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"[4/4] 写出 {OUT_CSV} / {OUT_JSON}", flush=True)
    print(json.dumps({k: summary[k] for k in
                      ("total_files", "distinct_contents", "redundant_copies", "duplicate_groups",
                       "sum_group_files", "sum_group_duplicates", "check_expected")},
                     ensure_ascii=False, indent=2), flush=True)
    print("duplicate_files_by_dir", json.dumps(summary["duplicate_files_by_dir"], ensure_ascii=False), flush=True)
    print("groups_by_primary_dup_source", json.dumps(summary["groups_by_primary_dup_source"], ensure_ascii=False), flush=True)
    print("done", round(time.time() - t0), "s", flush=True)


if __name__ == "__main__":
    main()
