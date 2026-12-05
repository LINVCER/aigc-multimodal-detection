"""重新核验论文目录：全量 MD5 → 内容去重 → 可解析/可读统计 → 与上次口径差异。

只读 E:\\大创论文\\data；结果写 thesis-audit 与 ledger。
可读性口径与上次一致：PyMuPDF 能打开且全文抽取字符数 > 0。
对同内容文件复用历史审计结果（同一 MD5 = 同一字节流），仅对新增内容重新解析。
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor

import pymupdf

ROOT = r"E:\大创论文\data"
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
PREV_REPORT = os.path.join(AUDIT, "thesis_batch_report.json")
PREV_MD5 = os.path.join(AUDIT, "md5_cache.json")
OUT_JSON = os.path.join(AUDIT, "thesis_recheck_20261205.json")


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        while True:
            b = fh.read(1024 * 1024)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def md5_job(item: tuple[str, str]) -> tuple[str, str]:
    rel, path = item
    try:
        return rel, md5_file(path)
    except OSError as e:
        return rel, f"ERR:{e}"


def audit_job(item: tuple[str, str]) -> dict:
    rel, path = item
    try:
        doc = pymupdf.open(path)
        try:
            pages = doc.page_count
            chars = sum(len(doc[i].get_text("text")) for i in range(pages))
        finally:
            doc.close()
        return {"rel": rel, "ok": True, "pages": pages, "chars": chars, "error": None}
    except Exception as e:
        return {"rel": rel, "ok": False, "pages": None, "chars": 0, "error": str(e)}


def load_jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return [json.loads(l) for l in f if l.strip()]


def load_json(path: str):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def main() -> None:
    t0 = time.time()
    prev = load_json(PREV_REPORT)
    prev_md5 = load_json(PREV_MD5)
    prev_rels = set(prev_md5)

    # ---------- 当前清单 ----------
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
            rel = os.path.relpath(p, ROOT)
            files[rel] = {"path": p, "size": st.st_size, "mtime": int(st.st_mtime)}
    cur_rels = set(files)
    print(f"[1/5] 当前 {len(files)} 个 PDF，{sum(v['size'] for v in files.values())/1024**3:.2f} GiB", flush=True)

    # ---------- 全量 MD5 ----------
    print("[2/5] 全量 MD5 ...", flush=True)
    cur_md5: dict[str, str] = {}
    jobs = [(rel, v["path"]) for rel, v in files.items()]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for i, (rel, h) in enumerate(pool.map(md5_job, jobs), 1):
            cur_md5[rel] = h
            if i % 500 == 0:
                print(f"    md5 {i}/{len(jobs)}  {time.time()-t0:.0f}s", flush=True)
    bad_md5 = [r for r, h in cur_md5.items() if not h or str(h).startswith("ERR")]
    print(f"    md5 完成，失败 {len(bad_md5)}", flush=True)

    # ---------- 历史审计元数据（仅用于内容未变的 rel） ----------
    meta_by_md5: dict[str, dict] = {}
    skipped_meta = 0
    rows = load_jsonl(os.path.join(AUDIT, "pdf_audit.jsonl"))
    for r in rows:
        rel = r["rel"]
        if prev_md5.get(rel) == cur_md5.get(rel):
            meta_by_md5[cur_md5[rel]] = {"ok": r.get("ok"), "pages": r.get("pages"),
                                         "chars": r.get("chars"), "error": r.get("error")}
        else:
            skipped_meta += 1
    m137 = load_json(os.path.join(AUDIT, "m137_audit.json"))
    for r in m137.get("files", []):
        rel = os.path.join("137硕士", r["rel"])
        a = r.get("audit") or {}
        if prev_md5.get(rel) == cur_md5.get(rel):
            meta_by_md5[cur_md5[rel]] = {"ok": a.get("ok"), "pages": a.get("pages"),
                                         "chars": a.get("chars"), "error": a.get("error")}
    print(f"[3/5] 历史审计可复用内容 {len(meta_by_md5)} 个；同 rel 内容变化 {skipped_meta} 个", flush=True)

    # ---------- 去重 ----------
    by_md5: dict[str, list[str]] = defaultdict(list)
    for rel, h in cur_md5.items():
        if h and not str(h).startswith("ERR"):
            by_md5[h].append(rel)
    for h in by_md5:
        by_md5[h].sort()

    def rank(rel: str):
        m = meta_by_md5.get(cur_md5[rel], {})
        readable = 1 if (m.get("ok") and (m.get("chars") or 0) > 0) else 0
        return (-readable, -(m.get("chars") or 0), rel.count(os.sep), len(rel), rel)

    canonical = {h: sorted(rels, key=rank)[0] for h, rels in by_md5.items()}

    # ---------- 新内容解析 ----------
    need = [(canonical[h], files[canonical[h]]["path"]) for h in by_md5 if h not in meta_by_md5]
    print(f"[4/5] 新增/变化内容需解析 {len(need)} 个", flush=True)
    if need:
        with ThreadPoolExecutor(max_workers=4) as pool:
            for i, r in enumerate(pool.map(audit_job, need), 1):
                meta_by_md5[cur_md5[r["rel"]]] = r
                if i % 100 == 0:
                    print(f"    parse {i}/{len(need)}  {time.time()-t0:.0f}s", flush=True)

    # ---------- 统计 ----------
    distinct = len(by_md5)
    ok_n = sum(1 for h in by_md5 if meta_by_md5.get(h, {}).get("ok"))
    readable_n = sum(1 for h in by_md5
                     if meta_by_md5.get(h, {}).get("ok") and (meta_by_md5.get(h, {}).get("chars") or 0) > 0)
    no_text_n = sum(1 for h in by_md5
                    if meta_by_md5.get(h, {}).get("ok") and (meta_by_md5.get(h, {}).get("chars") or 0) <= 0)
    open_fail_n = distinct - ok_n

    added = sorted(cur_rels - prev_rels)
    removed = sorted(prev_rels - cur_rels)
    changed = sorted(r for r in (cur_rels & prev_rels) if prev_md5.get(r) != cur_md5.get(r))
    added_by_dir = Counter(r.split(os.sep)[0] for r in added)
    added_new_content = [r for r in added if cur_md5[r] not in set(prev_md5.values())]
    added_dup_content = [r for r in added if cur_md5[r] in set(prev_md5.values())]
    removed_by_dir = Counter(r.split(os.sep)[0] for r in removed)
    new_md5 = set(by_md5) - set(prev_md5.values())
    gone_md5 = set(prev_md5.values()) - set(by_md5)
    new_content_readable = sum(1 for h in new_md5
                               if meta_by_md5.get(h, {}).get("ok") and (meta_by_md5.get(h, {}).get("chars") or 0) > 0)

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": ROOT,
        "current": {
            "files": len(files),
            "bytes": sum(v["size"] for v in files.values()),
            "gb": round(sum(v["size"] for v in files.values()) / 1024 ** 3, 2),
            "distinct_contents": distinct,
            "distinct_parseable": ok_n,
            "distinct_readable": readable_n,
            "distinct_no_text": no_text_n,
            "distinct_open_failed": open_fail_n,
            "md5_failed": len(bad_md5),
            "redundant_copies": len(files) - distinct,
            "duplicate_groups": sum(1 for rels in by_md5.values() if len(rels) > 1),
        },
        "previous": {
            "files": prev["total_files"],
            "bytes": prev["total_bytes"],
            "distinct_contents": prev["distinct_contents"],
            "distinct_readable": prev["distinct_readable"],
        },
        "diff": {
            "files_delta": len(files) - prev["total_files"],
            "bytes_delta": sum(v["size"] for v in files.values()) - prev["total_bytes"],
            "distinct_delta": distinct - prev["distinct_contents"],
            "readable_delta": readable_n - prev["distinct_readable"],
            "added_files": len(added),
            "added_by_dir": dict(added_by_dir.most_common()),
            "added_new_content": len(added_new_content),
            "added_duplicate_content": len(added_dup_content),
            "removed_files": len(removed),
            "removed_by_dir": dict(removed_by_dir.most_common()),
            "changed_files": len(changed),
            "new_content_hashes": len(new_md5),
            "new_content_readable": new_content_readable,
            "gone_content_hashes": len(gone_md5),
            "new_hashes": sorted(new_md5),
            "gone_hashes": sorted(gone_md5),
            "added_sample": added[:20],
            "removed_sample": removed[:20],
            "changed_sample": changed[:20],
        },
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"[5/5] 写入 {OUT_JSON}", flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    print(f"done {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
