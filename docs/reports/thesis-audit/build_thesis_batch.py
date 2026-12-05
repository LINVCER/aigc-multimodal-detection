"""论文批次准备：全量 MD5 → 内容级去重 → 年份保守判读 → manifest 草案。

只读 E:\\大创论文\\data，不改动任何 PDF；产物写到 thesis-audit 与仓库 raw/thesis。
年份规则（保守）：
1. 封面前 2 页「完成时间/提交日期/答辩日期/授予日期/毕业时间」等显式字段 → high
2. 前 6 页显式字段（页 3-6 只认显式字段）→ high
3. 封面前 2 页只出现唯一一个 1980-2026 年的年份 → medium
4. 封面含日期关键词的行里出现的年份，多值时取最大值 → medium
5. 文件名里的年份 → low（仅记录，不进 manifest）
6. 其余 → undetermined（year 留空，如实标注）
参考文献年份、PDF 元数据 creationDate（下载时间）一律不采纳。
"""
from __future__ import annotations

import csv
import json
import os
import re
import sys
import time
from collections import Counter, defaultdict
from multiprocessing import Pool

import pymupdf

ROOT = r"E:\大创论文\data"
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
REPO = r"e:\dachaung\aigc-multimodal-detection"
MANIFEST = os.path.join(REPO, "ml", "datasets", "text", "raw", "thesis", "manifest.csv")
MAX_YEAR = 2022
MIN_YEAR, MAX_PLAUSIBLE = 1980, 2026

CN = {"〇": 0, "零": 0, "○": 0, "o": 0, "O": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "两": 2,
      "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5, "六": 6, "陆": 6,
      "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9}
NUM_YEAR = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
CN_YEAR = re.compile(r"([二两][〇零○oO一二三四五六七八九]{3})\s*年")
FIELD = re.compile(
    r"(完成时间|论文完成时间|论文提交日期|提交日期|论文答辩日期|答辩日期|学位授予日期|授予日期|"
    r"毕业时间|毕业日期|定稿时间|答辩时间)"
    r"[^0-9〇零○oO一二三四五六七八九\n]{0,15}"
    r"([12][0-9〇零○oO一二三四五六七八九]{3})"
)
DATE_KW = re.compile(r"答辩|提交|完成|授予|毕业|日期|时间")


def token_year(tok: str) -> int | None:
    tok = tok.strip()
    if tok.isdigit() and len(tok) == 4:
        y = int(tok)
    elif len(tok) == 4 and all(c in CN for c in tok[1:]) and tok[0] in "二两":
        y = int("2" + "".join(str(CN[c]) for c in tok[1:]))
    else:
        return None
    return y if MIN_YEAR <= y <= MAX_PLAUSIBLE else None


def years_in(text: str) -> list[int]:
    out = [int(x) for x in NUM_YEAR.findall(text)]
    out += [y for y in (token_year(m) for m in CN_YEAR.findall(text)) if y]
    return [y for y in out if MIN_YEAR <= y <= MAX_PLAUSIBLE]


def pick_degree(text: str) -> str:
    head = text[:800]
    if "博士" in head and "硕士" not in head:
        return "博士"
    if "硕士" in head and "博士" not in head:
        return "硕士"
    nb, nm = text.count("博士"), text.count("硕士")
    if nb > nm and nb >= 2:
        return "博士"
    if nm > nb and nm >= 2:
        return "硕士"
    return ""


def read_pages(path: str, n: int) -> str:
    doc = pymupdf.open(path)
    try:
        return "\n".join(doc[i].get_text("text") for i in range(min(n, doc.page_count)))
    finally:
        doc.close()


def read_cover(path: str) -> tuple[str, str]:
    """返回 (前2页文本, 前6页文本)；页 3-6 只用于显式字段。"""
    doc = pymupdf.open(path)
    try:
        n = min(6, doc.page_count)
        texts = [doc[i].get_text("text") for i in range(n)]
    finally:
        doc.close()
    return "\n".join(texts[:2]), "\n".join(texts)


def decide_year(cover2: str, cover6: str, rel: str) -> dict:
    ev = []

    # 1/2 显式字段（前 2 页 high；3-6 页仍 high，字段本身足够强）
    for m in FIELD.finditer(cover2):
        y = token_year(m.group(2))
        if y:
            ev.append((y, "high", "cover_field", re.sub(r"\s+", " ", m.group(0))[:80]))
    if not ev:
        for m in FIELD.finditer(cover6):
            y = token_year(m.group(2))
            if y:
                ev.append((y, "high", "body_field", re.sub(r"\s+", " ", m.group(0))[:80]))
    if ev:
        y, conf, src, quote = sorted(ev, key=lambda x: x[0])[-1]
        return {"year": y, "confidence": conf, "source": src, "evidence": quote}

    # 3 封面唯一可接受年份
    ys = set(years_in(cover2))
    if len(ys) == 1:
        y = ys.pop()
        return {"year": y, "confidence": "medium", "source": "cover_unique",
                "evidence": f"封面仅出现一个年份 {y}"}

    # 4 含日期关键词的行
    ctx: list[tuple[int, str]] = []
    for line in cover2.splitlines():
        if DATE_KW.search(line):
            for y in years_in(line):
                ctx.append((y, re.sub(r"\s+", " ", line).strip()[:100]))
    if ctx:
        y = max(x[0] for x in ctx)
        quote = [q for v, q in ctx if v == y][0]
        return {"year": y, "confidence": "medium", "source": "cover_date_line",
                "evidence": f"{quote}（该行年份取最大 {y}）"}

    # 5 文件名年份，仅低置信
    fy = sorted(set(years_in(os.path.basename(rel))))
    if len(fy) == 1:
        return {"year": fy[0], "confidence": "low", "source": "filename",
                "evidence": f"文件名年份 {os.path.basename(rel)}"}

    return {"year": None, "confidence": "none", "source": "undetermined",
            "evidence": "封面/前6页无显式日期字段，前2页年份不唯一或缺失"}


def md5_file(path: str) -> str:
    import hashlib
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


def year_job(item: tuple[str, str]) -> dict:
    rel, path = item
    try:
        cover2, cover6 = read_cover(path)
        info = decide_year(cover2, cover6, rel)
        info["degree"] = pick_degree(cover2)
        info["rel"] = rel
        return info
    except Exception as e:  # 损坏 PDF 等
        return {"rel": rel, "year": None, "confidence": "none", "source": "error",
                "evidence": f"解析失败：{e}", "degree": ""}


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
    os.makedirs(AUDIT, exist_ok=True)
    os.makedirs(os.path.dirname(MANIFEST), exist_ok=True)

    # ---------- 文件清单 ----------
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
    print(f"[1/6] 文件 {len(files)} 个，{sum(v['size'] for v in files.values())/1024**3:.2f} GiB", flush=True)

    # ---------- 审计元数据 ----------
    meta: dict[str, dict] = {}
    for r in load_jsonl(os.path.join(AUDIT, "pdf_audit.jsonl")):
        meta[r["rel"]] = {"ok": r.get("ok"), "pages": r.get("pages"), "chars": r.get("chars")}
    m137 = load_json(os.path.join(AUDIT, "m137_audit.json"))
    m137_cover: dict[str, list[int]] = {}
    m137_degree: dict[str, str] = {}
    for r in m137.get("files", []):
        a = r.get("audit") or {}
        meta[os.path.join("137硕士", r["rel"])] = {
            "ok": a.get("ok"), "pages": a.get("pages"), "chars": a.get("chars")}
        m137_cover[os.path.join("137硕士", r["rel"])] = a.get("cover_years") or []
        m137_degree[os.path.join("137硕士", r["rel"])] = a.get("degree") or ""
    cover = {r["rel"]: r for r in load_jsonl(os.path.join(AUDIT, "cover_scan.jsonl"))}
    rep = {r["rel"]: r for r in load_jsonl(os.path.join(AUDIT, "rep_scan.jsonl"))}
    rescan = load_json(os.path.join(AUDIT, "cover_year_rescan.json"))

    # ---------- 全量 MD5 ----------
    cache_path = os.path.join(AUDIT, "md5_cache.json")
    cache: dict[str, str] = load_json(cache_path) if os.path.exists(cache_path) else {}
    # 用已有结果做种子
    for r in m137.get("files", []):
        if r.get("md5"):
            cache[os.path.join("137硕士", r["rel"])] = r["md5"]
    inv = load_json(os.path.join(AUDIT, "inventory.json"))
    for g in inv.get("summary", {}).get("exact_duplicates", []):
        for rel in g.get("files", []):
            cache[rel] = g["md5"]
    need = [(rel, v["path"]) for rel, v in files.items()
            if rel not in cache or not isinstance(cache[rel], str) or cache[rel].startswith("ERR")]
    print(f"[2/6] MD5：缓存 {len(files)-len(need)}，待算 {len(need)}", flush=True)
    if need:
        with Pool(4) as pool:
            for i, (rel, h) in enumerate(pool.imap_unordered(md5_job, need, chunksize=8), 1):
                cache[rel] = h
                if i % 300 == 0:
                    print(f"    md5 {i}/{len(need)}  {time.time()-t0:.0f}s", flush=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    bad_md5 = [r for r in files if str(cache.get(r, "")).startswith("ERR") or not cache.get(r)]
    print(f"    md5 完成，失败 {len(bad_md5)}", flush=True)

    # ---------- 内容去重 ----------
    by_md5: dict[str, list[str]] = defaultdict(list)
    for rel in files:
        h = cache.get(rel)
        if h and not str(h).startswith("ERR"):
            by_md5[h].append(rel)
    for h in by_md5:
        by_md5[h].sort()

    def rank(rel: str):
        m = meta.get(rel, {})
        readable = 1 if (m.get("ok") and (m.get("chars") or 0) > 0) else 0
        chars = m.get("chars") or 0
        return (-readable, -chars, rel.count(os.sep), len(rel), rel)

    canonical: dict[str, str] = {h: sorted(rels, key=rank)[0] for h, rels in by_md5.items()}
    print(f"[3/6] 去重：{len(files)} → {len(by_md5)} 个不同内容", flush=True)

    # ---------- 年份与学位判读（对 canonical 可读文件） ----------
    jobs: list[tuple[str, str]] = []
    for h, rel in canonical.items():
        m = meta.get(rel, {})
        if m.get("ok") is False:
            continue
        if (m.get("chars") or 0) <= 0:
            continue
        jobs.append((rel, files[rel]["path"]))
    print(f"[4/6] 年份判读：{len(jobs)} 篇可读 canonical", flush=True)
    info: dict[str, dict] = {}
    if jobs:
        with Pool(4) as pool:
            for i, r in enumerate(pool.imap_unordered(year_job, jobs, chunksize=8), 1):
                info[r["rel"]] = r
                if i % 250 == 0:
                    print(f"    year {i}/{len(jobs)}  {time.time()-t0:.0f}s", flush=True)

    # 同内容副本共享元数据：canonical 取不到学位/年份时，从同 md5 的其它副本补齐
    cluster_rels = {rel: rels for rels in by_md5.values() for rel in rels}
    recovered = 0
    for h, rels in by_md5.items():
        rel = canonical[h]
        r = info.get(rel)
        if r is None:
            continue
        if not r.get("degree"):
            for x in rels:
                d = (cover.get(x, {}).get("degree") or rep.get(x, {}).get("degree_cover")
                     or m137_degree.get(x) or "")
                if d in ("博士", "硕士"):
                    r["degree"] = d
                    break
        if r.get("year"):
            continue
        ys: set[int] = set()
        for x in rels:
            for src in (rep.get(x, {}).get("cover_years"), cover.get(x, {}).get("years"),
                        rescan.get(x), m137_cover.get(x)):
                for y in (src or []):
                    if MIN_YEAR <= int(y) <= MAX_PLAUSIBLE:
                        ys.add(int(y))
        if len(ys) == 1:
            y = ys.pop()
            r.update(year=y, confidence="medium", source="prior_scan_unique",
                     evidence=f"同内容副本历史前6页扫描仅出现唯一一个年份 {y}")
            recovered += 1
    print(f"    同内容副本补录：学位/年份已补齐，历史唯一年份 {recovered} 篇", flush=True)

    # ---------- 输出 ----------
    dedup_rows = []
    for h, rels in sorted(by_md5.items(), key=lambda kv: (-len(kv[1]), kv[1][0])):
        rel = canonical[h]
        m = meta.get(rel, {})
        dedup_rows.append({
            "md5": h, "size": files[rel]["size"], "n_files": len(rels),
            "canonical": rel, "duplicates": ";".join(x for x in rels if x != rel),
            "readable": 1 if (m.get("ok") and (m.get("chars") or 0) > 0) else 0,
            "degree": (info.get(rel, {}).get("degree") or (cover.get(rel, {}).get("degree") or "")
                       or (rep.get(rel, {}).get("degree_cover") or "")),
            "pages": m.get("pages"),
        })
    with open(os.path.join(AUDIT, "dedup_content.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["md5", "size", "n_files", "canonical", "duplicates",
                                          "readable", "degree", "pages"])
        w.writeheader()
        w.writerows(dedup_rows)

    year_rows = []
    for h, rel in canonical.items():
        m = meta.get(rel, {})
        r = info.get(rel)
        if r is None:
            if m.get("ok") is False:
                r = {"year": None, "confidence": "none", "source": "unreadable",
                     "evidence": "PDF 无法打开", "degree": ""}
            elif (m.get("chars") or 0) <= 0:
                r = {"year": None, "confidence": "none", "source": "no_text",
                     "evidence": "无文本层（扫描件），需 OCR", "degree": ""}
            else:
                r = {"year": None, "confidence": "none", "source": "not_scanned",
                     "evidence": "未判读", "degree": ""}
        degree = r.get("degree") or (cover.get(rel, {}).get("degree") or "") or (rep.get(rel, {}).get("degree_cover") or "")
        year_rows.append({
            "rel": rel, "year": r.get("year") or "", "source": r.get("source"),
            "confidence": r.get("confidence"), "degree": degree,
            "scenario": {"博士": "academic_phd", "硕士": "academic_master"}.get(degree, ""),
            "evidence": r.get("evidence", ""),
        })
    with open(os.path.join(AUDIT, "year_backfill.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["rel", "year", "source", "confidence", "degree",
                                          "scenario", "evidence"])
        w.writeheader()
        w.writerows(sorted(year_rows, key=lambda x: x["rel"]))

    # 同名不同内容
    by_name: dict[str, list[str]] = defaultdict(list)
    for h, rel in canonical.items():
        by_name[os.path.basename(rel)].append(rel)
    collisions = []
    for name, rels in sorted(by_name.items()):
        if len(rels) > 1:
            h_list = [next(h for h, r in canonical.items() if r == rel) for rel in rels]
            collisions.append({"name": name, "n_contents": len(rels),
                               "canonical_rels": " | ".join(rels),
                               "md5s": " | ".join(h_list)})
    with open(os.path.join(AUDIT, "collisions.csv"), "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["name", "n_contents", "canonical_rels", "md5s"])
        w.writeheader()
        w.writerows(collisions)
    collision_names = {c["name"] for c in collisions}

    # manifest：只收 可读 + 学位已知 + 年份 high/medium ≤2022 + 非同名校验冲突
    manifest_rows = []
    skip = Counter()
    for row in year_rows:
        rel = row["rel"]
        conf = row["confidence"]
        if not row["scenario"]:
            skip["scenario_unknown"] += 1
            continue
        if os.path.basename(rel) in collision_names:
            skip["name_collision"] += 1
            continue
        if conf not in ("high", "medium"):
            skip["year_unresolved"] += 1
            continue
        if row["year"] > MAX_YEAR:
            skip["year_gt_2022"] += 1
            continue
        manifest_rows.append({"file": os.path.basename(rel), "scenario": row["scenario"],
                              "year": row["year"], "names": ""})
    # basename 在 manifest 内必须唯一
    mnames = Counter(r["file"] for r in manifest_rows)
    if any(v > 1 for v in mnames.values()):
        raise SystemExit("manifest 内 basename 不唯一，检查 canonical 选择")
    manifest_rows.sort(key=lambda r: r["file"])
    with open(MANIFEST, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["file", "scenario", "year", "names"])
        w.writeheader()
        w.writerows(manifest_rows)

    # ---------- 汇总 ----------
    readable_n = sum(1 for r in year_rows if r["source"] not in ("unreadable", "no_text", "not_scanned"))
    conf = Counter(r["confidence"] for r in year_rows)
    determined = [r for r in year_rows if r["year"]]
    le2022 = [r for r in determined if r["year"] <= MAX_YEAR]
    gt2022 = [r for r in determined if r["year"] > MAX_YEAR]
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "root": ROOT,
        "total_files": len(files),
        "total_bytes": sum(v["size"] for v in files.values()),
        "distinct_contents": len(by_md5),
        "distinct_readable": readable_n,
        "distinct_unreadable": len(year_rows) - readable_n,
        "redundant_copies": len(files) - sum(1 for _ in by_md5),
        "duplicate_groups": sum(1 for rels in by_md5.values() if len(rels) > 1),
        "duplicate_files_in_groups": sum(len(rels) for rels in by_md5.values() if len(rels) > 1),
        "md5_failed": len(bad_md5),
        "year": {
            "determined": len(determined),
            "by_confidence": {"high": conf.get("high", 0), "medium": conf.get("medium", 0),
                              "low": conf.get("low", 0), "none": conf.get("none", 0)},
            "undetermined": sum(1 for r in year_rows if not r["year"]),
            "le_2022": len(le2022),
            "gt_2022": len(gt2022),
            "min": min((r["year"] for r in determined), default=None),
            "max": max((r["year"] for r in determined), default=None),
        },
        "degree": {
            "phd": sum(1 for r in year_rows if r["scenario"] == "academic_phd"),
            "master": sum(1 for r in year_rows if r["scenario"] == "academic_master"),
            "unknown": sum(1 for r in year_rows if not r["scenario"]),
        },
        "name_collisions": {"groups": len(collisions), "names": sorted(collision_names)},
        "manifest": {
            "path": os.path.relpath(MANIFEST, REPO).replace(os.sep, "/"),
            "rows": len(manifest_rows),
            "scenarios": dict(Counter(r["scenario"] for r in manifest_rows)),
            "year_min": min((r["year"] for r in manifest_rows), default=None),
            "year_max": max((r["year"] for r in manifest_rows), default=None),
            "skipped": dict(skip),
        },
    }
    with open(os.path.join(AUDIT, "thesis_batch_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"[5/6] 产物：dedup_content.csv / year_backfill.csv / collisions.csv / thesis_batch_report.json", flush=True)
    print(f"[6/6] manifest {len(manifest_rows)} 行 → {MANIFEST}", flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    print(f"done {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
