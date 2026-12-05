"""补解压 硕士3.zip 中缺失的 99 个 PDF 到 data\\硕士3。

安全约束：
- 不覆盖、不改动任何已有文件：先解压到仓库外暂存目录并校验 MD5，再以 "xb" 独占方式写入 data；
- 写入前确认目标不存在、99 个 MD5 均不在现有 data 中；
- 写入后全量重算 data 的 MD5、文件数、去重篇数，并核对旧文件 size/mtime/MD5 未变；
- 只读 ZIP，不修改 ZIP；成功后清理暂存目录。
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import time
import zipfile
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

DATA = r"E:\大创论文\data"
WANG = r"E:\大创论文\王"
AUDIT = r"e:\dachaung\2026-11-28\thesis-audit"
STAGING = r"e:\dachaung\2026-12-05\thesis-extract-staging"
REPORT = os.path.join(AUDIT, "extract_master3_report.json")
FORBIDDEN = set('<>:"/\\|?*')


def md5_file(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as fh:
        for b in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def md5_rel(rel: str) -> tuple[str, str]:
    return rel, md5_file(os.path.join(DATA, rel))


def decode_zip_name(info: zipfile.ZipInfo) -> str:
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


def snapshot() -> dict[str, tuple[int, int]]:
    out = {}
    for dirpath, _, filenames in os.walk(DATA):
        for fn in filenames:
            if fn.lower().endswith(".pdf"):
                p = os.path.join(dirpath, fn)
                st = os.stat(p)
                out[os.path.relpath(p, DATA)] = (st.st_size, st.st_mtime_ns)
    return out


def safe_parts(inner: str) -> list[str]:
    parts = [p for p in inner.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise ValueError(f"非法内层路径：{inner}")
    for p in parts:
        if any(c in FORBIDDEN for c in p) or p.rstrip(". ") != p:
            raise ValueError(f"Windows 非法文件名：{inner} -> {p}")
    return parts


def main() -> None:
    t0 = time.time()
    missing = list(csv.DictReader(open(os.path.join(AUDIT, "wang_missing_files.csv"), encoding="utf-8-sig")))
    assert len(missing) == 99, len(missing)
    assert {r["zip"] for r in missing} == {"硕士3.zip"}
    assert len({r["md5"] for r in missing}) == 99

    before = snapshot()
    assert len(before) == 3214, len(before)
    print(f"before files={len(before)} bytes={sum(v[0] for v in before.values())}", flush=True)

    # 现有 data 的 MD5（复用缓存，仅补算新增批次）
    cache = json.load(open(os.path.join(AUDIT, "md5_cache.json"), encoding="utf-8"))
    before_md5 = {r: cache[r] for r in before if r in cache and cache[r]}
    todo = [r for r in before if r not in before_md5]
    if todo:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for rel, h in ex.map(md5_rel, todo):
                before_md5[rel] = h
    assert len(before_md5) == 3214
    before_distinct = set(before_md5.values())
    assert len(before_distinct) == 1999, len(before_distinct)
    assert all(r["md5"] not in before_distinct for r in missing)
    print(f"before distinct={len(before_distinct)}  {time.time()-t0:.0f}s", flush=True)

    # 目标目录必须不存在
    target_root = os.path.join(DATA, "硕士3")
    assert not os.path.exists(target_root), f"目标已存在：{target_root}"
    targets = {}
    for r in missing:
        parts = safe_parts(r["inner_path"])
        targets[(r["zip"], r["inner_path"])] = os.path.join(DATA, *parts)

    # ZIP 内按解码后的名字索引
    zpath = os.path.join(WANG, "硕士3.zip")
    with zipfile.ZipFile(zpath) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir() and i.filename.lower().endswith(".pdf")]
        by_name = {decode_zip_name(i): i for i in infos}
        assert len(by_name) == len(infos), "ZIP 内解码后文件名有重复"
        for r in missing:
            assert r["inner_path"] in by_name, r["inner_path"]
            assert by_name[r["inner_path"]].file_size == int(r["size_bytes"])

        # 1) 暂存并校验
        if os.path.exists(STAGING):
            raise SystemExit(f"暂存目录已存在，先人工检查：{STAGING}")
        for r in missing:
            info = by_name[r["inner_path"]]
            parts = safe_parts(r["inner_path"])
            stg = os.path.join(STAGING, *parts)
            os.makedirs(os.path.dirname(stg), exist_ok=True)
            h = hashlib.md5()
            with zf.open(info) as src, open(stg, "xb") as dst:
                for b in iter(lambda: src.read(1024 * 1024), b""):
                    h.update(b)
                    dst.write(b)
            assert os.path.getsize(stg) == int(r["size_bytes"])
            assert h.hexdigest() == r["md5"], f"暂存 MD5 不符：{r['inner_path']}"
        print(f"staged 99 files  {time.time()-t0:.0f}s", flush=True)

    # 2) 写入 data，独占创建
    for r in missing:
        assert not os.path.exists(targets[(r["zip"], r["inner_path"])])
    for r in missing:
        stg = os.path.join(STAGING, *safe_parts(r["inner_path"]))
        dst = targets[(r["zip"], r["inner_path"])]
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        h = hashlib.md5()
        with open(stg, "rb") as src, open(dst, "xb") as out:
            for b in iter(lambda: src.read(1024 * 1024), b""):
                h.update(b)
                out.write(b)
        assert h.hexdigest() == r["md5"], f"写入后 MD5 不符：{r['inner_path']}"
    print(f"copied to data  {time.time()-t0:.0f}s", flush=True)

    # 3) 写后核对
    after = snapshot()
    new_files = set(after) - set(before)
    assert len(new_files) == 99, len(new_files)
    assert len(after) == 3313, len(after)
    unchanged = all(after[r] == before[r] for r in before)
    assert unchanged, "已有文件的 size/mtime 发生变化"
    assert set(targets.values()) == {os.path.join(DATA, *safe_parts(r["inner_path"])) for r in missing}

    # 全量重算 MD5
    after_md5 = {}
    rels = sorted(after)
    with ThreadPoolExecutor(max_workers=4) as ex:
        for i, (rel, h) in enumerate(ex.map(md5_rel, rels), 1):
            after_md5[rel] = h
            if i % 500 == 0:
                print(f"  md5 {i}/{len(rels)}  {time.time()-t0:.0f}s", flush=True)
    after_distinct = set(after_md5.values())
    assert len(after_distinct) == 2098, len(after_distinct)
    assert all(after_md5[r] == before_md5[r] for r in before), "已有文件 MD5 发生变化"
    new_hashes = {after_md5[r] for r in new_files}
    assert len(new_hashes) == 99
    assert new_hashes.isdisjoint(before_distinct)

    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source_zip": zpath,
        "target_dir": target_root,
        "before": {
            "files": len(before),
            "bytes": sum(v[0] for v in before.values()),
            "distinct_contents": len(before_distinct),
        },
        "after": {
            "files": len(after),
            "bytes": sum(v[0] for v in after.values()),
            "distinct_contents": len(after_distinct),
        },
        "new": {
            "files": len(new_files),
            "bytes": sum(after[r][0] for r in new_files),
            "distinct_contents": len(new_hashes),
        },
        "checks": {
            "new_files_exactly_99": len(new_files) == 99,
            "new_hashes_disjoint_from_existing": new_hashes.isdisjoint(before_distinct),
            "new_hashes_distinct": len(new_hashes) == 99,
            "existing_size_mtime_unchanged": unchanged,
            "existing_md5_unchanged": all(after_md5[r] == before_md5[r] for r in before),
            "after_distinct_2098": len(after_distinct) == 2098,
        },
    }
    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    shutil.rmtree(STAGING)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    print(f"done {time.time()-t0:.0f}s", flush=True)


if __name__ == "__main__":
    main()
