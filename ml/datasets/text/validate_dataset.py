"""
数据进训练前的校验关口
======================

入库产物（ingest_thesis / build_dataset / paraphrase_augment 的 JSONL）进 build_dataset 切分与训练之前必须过这一步。
格式错只是一部分，更要紧的是内容：混进来的声明、致谢、页眉、参考文献，以及评测集与训练集之间的泄漏。

用法::

    # 校验一批或多批 JSONL；评测集与训练集一起传，才能查跨集泄漏
    python -m ml.datasets.text.validate_dataset \
        ml/datasets/text/data/evalsets/eval_real_thesis.jsonl ml/datasets/text/raw/custom/thesis_human.jsonl \
        --report ml/datasets/text/data/validate-report.json

    # 顺带生成人工抽查页：左边 PDF 原页截图（需 pymupdf），右边切出的段落
    python -m ml.datasets.text.validate_dataset raw/custom/thesis_human.jsonl \
        --review-html review.html --pdf-root ml/datasets/text/raw/thesis --review-n 30

    python -m ml.datasets.text.validate_dataset --selftest

检查分两级：
- error：行级不合格（schema、meta 必填、残留声明 / 致谢 / 页眉 / 参考文献 / PII、论文年份越界），
  或数据集级问题（同一篇跨训练与评测、评测集学校出现在训练集、跨集重复文本）。超过 --max-error-rate 退出码 1。
- warning：不拦截，但要在抽查时重点看（段首段尾不完整、疑似章节标题残留、OCR 噪声偏高、同集重复）。
- 批次统计（--stats 传入 ingest_thesis 的 *.stats.json）：跳过率、0 段入集篇数、切段错位、终点判早、
  自动抽名占比、章节覆盖，任一项不达标即不通过。

报告里带文本片段，可能含未打码的 PII，只留本地，不入 git。
"""
from __future__ import annotations

import argparse
import base64
import html
import json
import os
import random
import re
import sys
from collections import Counter, defaultdict

from ml.datasets.text.schema import MAX_CHARS, MIN_CHARS, REQUIRED_META, TextSample, content_hash

TRAIN_SPLITS = {"", "train", "val"}
MAX_EXAMPLES = 5
THESIS_MAX_YEAR = 2022

# 残留模式：命中即 error。只对论文类来源（origin=thesis）做，公开集的问答体会误伤
RESIDUE: dict[str, re.Pattern] = {
    "declaration": re.compile(r"本人郑重声明|所呈交的?学位论文|学位论文作者完全了解|版权使用授权|原创性声明|独创性声明"),
    "acknowledgement": re.compile(r"致\s*谢|感谢(我的)?(导师|老师|家人|父母|同学|师兄|师姐|师弟|师妹)|谨向.{0,12}致以"),
    "achievement": re.compile(r"攻\s*读.{0,12}学\s*位\s*期\s*间|在(学|读)期间.{0,10}(发表|成果)"),
    # 只认方括号编号；正文里「（1）研究对象……」这种列表项是正常内容，不能当参考文献拦
    "reference": re.compile(r"\[(J|M|D|C|N|R|S|P|EB/OL|DB/OL|J/OL)\]|^\s*[\[［]\d{1,4}[\]］]"),
    "running_header": re.compile(r"(大学|学院|研究院).{0,6}(硕士|博士|学士)?.{0,4}学位论文"),
    "toc": re.compile(r"[.…·]{4,}\s*\d+"),
    "pii": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+-]+@[\w-]+\.[\w.]+|(?<!\d)\d{17}[\dXx](?!\d)|学\s*号\s*[:：]?\s*\d{6,}"),
}
# 疑似章节标题残留：正文里「如第3章所述」也会命中，所以只记 warning
CHAPTER_INLINE = re.compile(r"(^|[。！？\s])第\s*[一二三四五六七八九十0-9]+\s*章\s*[^\s，。、；所将中的]{2,20}")
BAD_START = tuple("，。、；：）》」”,.;:)!?！？")
GOOD_END = tuple("。！？!?；;…”」）).")
SPACED_CJK = re.compile(r"(?<=[一-鿿]) (?=[一-鿿])")
OCR_TYPOS = ("研宄", "屮", "论丈")


def _year(v) -> int | None:
    m = re.search(r"(19|20)\d{2}", str(v or ""))
    return int(m.group(0)) if m else None


def check_row(d: dict, args: argparse.Namespace) -> tuple[TextSample | None, list[str], list[str]]:
    """单行校验，返回 (样本或 None, error 规则列表, warning 规则列表)。"""
    errors: list[str] = []
    warns: list[str] = []
    try:
        s = TextSample.from_dict(d)
    except Exception:
        return None, ["schema"], warns
    text = s.text
    if not (MIN_CHARS <= len(text) <= MAX_CHARS):
        errors.append("length")
    for key in REQUIRED_META.get(s.origin, ()):
        if s.meta.get(key) in (None, ""):
            errors.append("meta_missing")
            break
    if s.split not in TRAIN_SPLITS and (s.meta.get("llm_trim") or {}).get("deleted"):
        # 评测集决定真论文误报率，只能是作者原文，大模型删改过的段不准进
        errors.append("llm_edit_in_eval")
    if s.origin == "thesis":
        y = _year(s.meta.get("year"))
        if s.label == 0 and y is not None and y > THESIS_MAX_YEAR:
            errors.append("year_after_chatgpt")
        ps, pe = s.meta.get("page_start"), s.meta.get("page_end")
        if isinstance(ps, int) and isinstance(pe, int) and not (1 <= ps <= pe):
            errors.append("page_range")
        for rule, pat in RESIDUE.items():
            if pat.search(text):
                errors.append(rule)
        if CHAPTER_INLINE.search(text):
            warns.append("chapter_inline")
        if text.lstrip().startswith(BAD_START):
            warns.append("incomplete_start")
        if not text.rstrip().endswith(GOOD_END):
            warns.append("incomplete_end")
        noise = (len(SPACED_CJK.findall(text)) + 3 * sum(text.count(t) for t in OCR_TYPOS)) * 100 / max(len(text), 1)
        if noise > args.warn_ocr_noise:
            warns.append("ocr_noise")
    return s, errors, warns


def validate(paths: list[str], args: argparse.Namespace) -> tuple[dict, list[dict]]:
    """逐文件逐行校验 + 数据集级泄漏检查，返回 (报告, 通过行级校验的行)。"""
    err_cnt: Counter = Counter()
    warn_cnt: Counter = Counter()
    examples: dict[str, list[dict]] = defaultdict(list)
    rows_ok: list[dict] = []
    total = bad_rows = 0
    doc_splits: dict[str, set[str]] = defaultdict(set)
    school_sides: dict[str, set[str]] = defaultdict(set)
    hash_where: dict[str, set[str]] = defaultdict(set)
    by_file: dict[str, Counter] = {}

    def note(rule: str, level: Counter, where: dict) -> None:
        level[rule] += 1
        if len(examples[rule]) < MAX_EXAMPLES:
            examples[rule].append(where)

    for path in paths:
        fc: Counter = Counter()
        with open(path, encoding="utf-8") as f:
            for ln, line in enumerate(f, 1):
                if not line.strip():
                    continue
                total += 1
                fc["rows"] += 1
                where = {"file": os.path.basename(path), "line": ln}
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    bad_rows += 1
                    fc["bad"] += 1
                    note("json", err_cnt, where)
                    continue
                s, errors, warns = check_row(d, args)
                if s is not None:
                    where.update({"doc_id": s.doc_id, "page": s.meta.get("page_start"), "snippet": s.text[:80]})
                    side = "eval" if s.split not in TRAIN_SPLITS else "train"
                    doc_splits[s.doc_id].add(side)
                    hash_where[content_hash(s.text)].add(side)
                    school = s.meta.get("school")
                    if school:
                        school_sides[school].add(side)
                for r in errors:
                    note(r, err_cnt, where)
                for r in warns:
                    note(r, warn_cnt, where)
                if errors:
                    bad_rows += 1
                    fc["bad"] += 1
                else:
                    rows_ok.append(d)
        by_file[os.path.basename(path)] = fc

    leak_docs = sorted(k for k, v in doc_splits.items() if len(v) > 1)
    leak_schools = sorted(k for k, v in school_sides.items() if len(v) > 1)
    cross_dup = sum(1 for v in hash_where.values() if len(v) > 1)
    dataset_errors = {"doc_in_train_and_eval": len(leak_docs), "school_in_train_and_eval": len(leak_schools),
                      "text_in_train_and_eval": cross_dup}
    error_rate = bad_rows / total if total else 0.0
    passed = total > 0 and error_rate <= args.max_error_rate and not any(dataset_errors.values())
    report = {
        "files": paths, "rows": total, "bad_rows": bad_rows, "error_rate": round(error_rate, 6),
        "max_error_rate": args.max_error_rate, "passed": passed,
        "errors": dict(err_cnt), "warnings": dict(warn_cnt), "dataset_errors": dataset_errors,
        "leak_doc_ids": leak_docs[:20], "leak_schools": leak_schools[:20],
        "by_file": {k: dict(v) for k, v in by_file.items()},
        "examples": dict(examples),
    }
    return report, rows_ok


CORE_SECTIONS = {"方法", "实验", "结果", "结论"}


def check_stats(paths: list[str], args: argparse.Namespace) -> dict:
    """入库统计（ingest_thesis 产出的 *.stats.json）的批次关口：逐项对照阈值，任一项不达标即不通过。"""
    checks: list[dict] = []
    for path in paths:
        with open(path, encoding="utf-8") as f:
            st = json.load(f)
        ingested = [x for x in st.get("per_file", []) if not x.get("skip")]
        # 年份晚于上限是正常过滤，不算质量问题；缺年份、无姓名、OCR、排除率过高才算
        quality_skip = sum(st.get(k, 0) for k in ("skipped_no_year", "skipped_no_names", "skipped_ocr_noisy",
                                                  "skipped_over_excluded"))
        attempted = len(ingested) + quality_skip + st.get("skipped_year", 0)
        secs = {k for k, v in (st.get("by_section") or {}).items() if v and k != "正文"}
        unmatched = {x["file"]: (x.get("excluded") or {}).get("unmatched", 0) for x in ingested}
        auto_only = [x["file"] for x in ingested if x.get("names_source") == "auto"]
        kept_zero = [x["file"] for x in ingested if not x.get("kept")]
        items = [
            ("skip_ratio", quality_skip / attempted if attempted else 1.0, "<=", args.max_skip_ratio, []),
            ("kept_zero_docs", len(kept_zero), "<=", args.max_kept_zero, kept_zero),
            ("max_unmatched_per_doc", max(unmatched.values(), default=0), "<=", args.max_unmatched_per_doc,
             [k for k, v in unmatched.items() if v > args.max_unmatched_per_doc]),
            ("suspect_early_end", len(st.get("suspect_early_end") or []), "<=", args.max_early_end,
             st.get("suspect_early_end") or []),
            ("auto_names_ratio", len(auto_only) / len(ingested) if ingested else 0.0, "<=",
             args.max_auto_names_ratio, auto_only),
            ("section_kinds", len(secs), ">=", args.min_section_kinds, sorted(secs)),
            ("has_core_section", int(bool(secs & CORE_SECTIONS)), ">=", 1, sorted(secs & CORE_SECTIONS)),
        ]
        for name, val, op, limit, files in items:
            ok = val <= limit if op == "<=" else val >= limit
            checks.append({"stats": os.path.basename(path), "check": name, "value": round(val, 3), "op": op,
                           "limit": limit, "passed": ok, "detail": files[:20]})
    failed = [c for c in checks if not c["passed"]]
    return {"passed": bool(checks) and not failed, "failed": [f"{c['stats']}:{c['check']}" for c in failed],
            "checks": checks}


# ---------------------------------------------------------------------------
# 人工抽查页：PDF 原页截图 + 切出的段落，逐条标通过 / 不通过，结果可导出 JSON
# ---------------------------------------------------------------------------

def _find_pdf(root: str, fname: str, md5: str, cache: dict) -> str | None:
    if not cache:
        for r, _, fs in os.walk(root):
            for f in fs:
                if f.lower().endswith(".pdf"):
                    cache.setdefault(f, []).append(os.path.join(r, f))
    from ml.datasets.text.ingest_thesis import file_md5
    for p in cache.get(fname, []):
        if not md5 or file_md5(p) == md5:
            return p
    return None


def _render_pages(pdf: str, pages: list[int], text: str) -> list[str]:
    """渲染指定页为 PNG（base64），用段落里不含打码标记的片段在页面上高亮定位。"""
    import fitz  # PyMuPDF
    snippets = [x for x in re.split(r"\[[A-Z]+\]", re.sub(r"\s+", "", text)) if len(x) >= 10]
    probes = [snippets[0][:10], snippets[-1][-10:]] if snippets else []
    out: list[str] = []
    with fitz.open(pdf) as doc:
        for pno in pages:
            if not 1 <= pno <= doc.page_count:
                continue
            page = doc[pno - 1]
            for probe in probes:
                for rect in page.search_for(probe):
                    page.add_highlight_annot(rect)
            pix = page.get_pixmap(matrix=fitz.Matrix(1.3, 1.3))
            out.append(base64.b64encode(pix.tobytes("png")).decode())
    return out


def select_review(rows: list[dict], n: int, seed: int, strategy: str = "risk") -> list[dict]:
    """
    抽查选段。risk（默认）：按学校分组（无学校按文件）轮流抽，保证每校都看到；组内优先抽切段高风险的段
    （meta.risk：紧挨被排除段、续接段、截过句、全篇首末段）和触发 warning 的段。random：纯随机。
    """
    rng = random.Random(seed)
    pool = [r for r in rows if (r.get("meta") or {}).get("page_start")]
    if strategy == "random":
        return rng.sample(pool, min(n, len(pool)))
    wargs = argparse.Namespace(warn_ocr_noise=0.5)
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in pool:
        m = r["meta"]
        groups[m.get("school") or m.get("file", "")].append(r)
    queues = []
    for g in groups.values():
        rng.shuffle(g)
        g.sort(key=lambda r: -(len(r["meta"].get("risk") or []) + 2 * len(check_row(r, wargs)[2])))
        queues.append(g)
    rng.shuffle(queues)
    picked: list[dict] = []
    while len(picked) < n and any(queues):
        for q in queues:
            if q and len(picked) < n:
                picked.append(q.pop(0))
    return picked


def write_review_html(rows: list[dict], out: str, pdf_root: str, n: int, seed: int, strategy: str = "risk") -> int:
    try:
        import fitz  # noqa: F401
    except ImportError as e:
        raise SystemExit("生成抽查页需要 pymupdf：pip install pymupdf") from e
    picked = select_review(rows, n, seed, strategy)
    cache: dict = {}
    cards: list[str] = []
    for i, r in enumerate(picked, 1):
        m = r["meta"]
        pdf = _find_pdf(pdf_root, m.get("file", ""), m.get("md5", ""), cache)
        pages = list(range(m["page_start"], min(m["page_end"], m["page_start"] + 1) + 1))
        imgs = _render_pages(pdf, pages, r["text"]) if pdf else []
        img_html = "".join(f'<img src="data:image/png;base64,{b}">' for b in imgs) or "<p class=miss>找不到原 PDF</p>"
        cards.append(
            f'<section data-id="{i}" data-doc="{html.escape(r.get("doc_id", ""))}" data-page="{m["page_start"]}">'
            f'<div class=pdf>{img_html}</div><div class=txt>'
            f'<p class=meta>#{i} · {html.escape(m.get("file", ""))} · 第 {m["page_start"]}–{m["page_end"]} 页 · {html.escape(str(m.get("section")))}{(" · 风险 " + html.escape(",".join(m.get("risk") or []))) if m.get("risk") else ""}</p>'
            f'<p class=body>{html.escape(r["text"])}</p>'
            f'<label><input type=radio name=r{i} value=pass> 通过</label> '
            f'<label><input type=radio name=r{i} value=fail> 不通过</label> '
            f'<input class=note placeholder="不通过原因（声明 / 致谢 / 页眉 / 切断 / 人名 …）"></div></section>')
    page = f"""<!doctype html><meta charset=utf-8><title>论文段落抽查</title>
<style>body{{font:14px/1.6 system-ui;margin:20px;background:#f6f7f9}}section{{display:flex;gap:16px;background:#fff;
margin:0 0 16px;padding:12px;border-radius:8px}}.pdf{{flex:1.2;overflow:auto;max-height:720px}}.pdf img{{width:100%;
border:1px solid #ddd;margin-bottom:6px}}.txt{{flex:1}}.meta{{color:#666}}.body{{white-space:pre-wrap;background:#fafafa;
padding:8px}}.note{{width:100%;margin-top:6px}}.miss{{color:#c00}}button{{position:sticky;top:8px}}</style>
<h2>论文段落抽查（{len(cards)} 段）</h2><p>对照左侧原页（黄色为段落首尾定位），判断这段是不是正文、边界是否切对、有无残留人名。</p>
<button onclick="exp()">导出结果 JSON</button>{''.join(cards)}
<script>function exp(){{const o=[...document.querySelectorAll('section')].map(s=>({{id:+s.dataset.id,doc_id:s.dataset.doc,
page:+s.dataset.page,result:(s.querySelector('input[type=radio]:checked')||{{}}).value||null,note:s.querySelector('.note').value}}));
const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(o,null,1)],{{type:'application/json'}}));
a.download='review-result.json';a.click()}}</script>"""
    with open(out, "w", encoding="utf-8") as f:
        f.write(page)
    return len(cards)


def _selftest() -> None:
    """离线自测：构造合格行、各类残留行与跨集泄漏，校验规则命中与通过判定。"""
    import tempfile

    body = "本研究围绕城市交通流量预测问题展开系统分析，结合历史观测数据与多源外部因素构建预测模型，并在多个真实路网上验证了方法的有效性与稳定性。" * 2
    meta = {"file": "a.pdf", "md5": "x" * 32, "page_start": 12, "page_end": 12, "section": "方法", "year": 2019, "school": "甲大学"}

    def row(text: str, split: str = "", doc: str = "thesis-a", **kw) -> dict:
        return {"text": text, "label": 0, "scenario": "academic_master", "source": "human", "augment": "none",
                "origin": "thesis", "doc_id": doc, "split": split, "meta": {**meta, **kw}}

    good = [row(body), row("在此基础上，" + body)]
    bad = {
        "declaration": row("本人郑重声明：所呈交的学位论文是本人在导师指导下独立完成的研究成果。" + body),
        "acknowledgement": row("感谢导师[NAME]三年来的悉心指导。" + body),
        "achievement": row("攻读硕士学位期间发表的学术论文与科研成果如下所列。" + body),
        "reference": row(body + "谢雨萍. 城市路网建模[J]. 系统工程, 2018."),
        "running_header": row(body + "重庆大学硕士学位论文"),
        "pii": row(body + "联系电话 13812345678。"),
        "year_after_chatgpt": row(body, year=2024),
        "meta_missing": row(body, page_start=None),
        "length": row("太短的段落。"),
    }
    with tempfile.TemporaryDirectory() as d:
        train = os.path.join(d, "train.jsonl")
        with open(train, "w", encoding="utf-8") as f:
            for r in good + list(bad.values()):
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.write("{坏行\n")
        args = argparse.Namespace(max_error_rate=0.0, warn_ocr_noise=0.5)
        rep, ok_rows = validate([train], args)
        for rule in bad:
            assert rep["errors"].get(rule, 0) >= 1, f"{rule} 未命中：{rep['errors']}"
        assert rep["errors"].get("json") == 1 and len(ok_rows) == 2 and not rep["passed"], rep
        assert not any(rep["dataset_errors"].values()), rep["dataset_errors"]

        # 干净数据通过；评测集与训练集同一篇 / 同一学校 → 数据集级 error
        clean = os.path.join(d, "clean.jsonl")
        evals = os.path.join(d, "eval.jsonl")
        with open(clean, "w", encoding="utf-8") as f:
            f.write("\n".join(json.dumps(r, ensure_ascii=False) for r in good) + "\n")
        rep, _ = validate([clean], args)
        assert rep["passed"] and rep["bad_rows"] == 0, rep
        with open(evals, "w", encoding="utf-8") as f:
            f.write(json.dumps(row("另一段正文，" + body, split="eval_real_thesis"), ensure_ascii=False) + "\n")
        rep, _ = validate([clean, evals], args)
        de = rep["dataset_errors"]
        assert de["doc_in_train_and_eval"] == 1 and de["school_in_train_and_eval"] == 1 and not rep["passed"], de

        # 评测集出现大模型删改过的段 → error；训练集允许
        trimmed = {"model": "stub", "verdict": "trim", "deleted": ["重庆大学硕士学位论文"]}
        assert "llm_edit_in_eval" in check_row(row(body, split="eval_real_thesis", llm_trim=trimmed), args)[1]
        assert "llm_edit_in_eval" not in check_row(row(body, llm_trim=trimmed), args)[1]

        # 风险抽查：每校都抽到，组内高风险段优先
        pool = [row(body + str(i), doc=f"d{i}", school=f"校{i % 3}", risk=(["cont"] if i == 4 else [])) for i in range(12)]
        picked = select_review(pool, 3, 0)
        assert {r["meta"]["school"] for r in picked} == {"校0", "校1", "校2"}, picked
        assert any(r["meta"]["risk"] for r in picked if r["meta"]["school"] == "校1"), picked
        assert len(select_review(pool, 5, 0, "random")) == 5

        # 批次统计关口：合格批次通过；试点式问题批次（无清单姓名、终点判早、切段错位、章节单一）逐项拦下
        sargs = argparse.Namespace(max_skip_ratio=0.2, max_kept_zero=0, max_unmatched_per_doc=9, max_early_end=0,
                                   max_auto_names_ratio=0.2, min_section_kinds=4)
        doc = {"skip": None, "kept": 10, "names_source": "manifest", "excluded": {"unmatched": 1}}
        good_st = {"skipped_year": 3, "skipped_no_names": 1, "suspect_early_end": [],
                   "by_section": {"摘要": 5, "引言": 10, "方法": 20, "实验": 10, "结论": 5},
                   "per_file": [{**doc, "file": f"t{i}.pdf"} for i in range(10)]}
        bad_st = {"skipped_no_year": 5, "suspect_early_end": ["x.pdf"], "by_section": {"摘要": 5, "引言": 3},
                  "per_file": [{**doc, "file": "x.pdf", "kept": 0, "names_source": "auto"},
                               {**doc, "file": "y.pdf", "excluded": {"unmatched": 30}}]}
        paths = []
        for name, st in (("good", good_st), ("bad", bad_st)):
            paths.append(os.path.join(d, f"{name}.stats.json"))
            with open(paths[-1], "w", encoding="utf-8") as f:
                json.dump(st, f, ensure_ascii=False)
        gate = check_stats(paths[:1], sargs)
        assert gate["passed"], gate
        gate = check_stats(paths[1:], sargs)
        failed = {x.split(":")[1] for x in gate["failed"]}
        assert failed == {"skip_ratio", "kept_zero_docs", "max_unmatched_per_doc", "suspect_early_end",
                          "auto_names_ratio", "section_kinds", "has_core_section"}, failed
    print(f"validate_dataset selftest ok：{len(bad)} 类行级问题全部命中，跨集泄漏（同篇 / 同校）与评测集大模型删改可拦截，按校按风险抽查生效，批次统计 7 项阈值可拦截")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("inputs", nargs="*", help="待校验的 JSONL；评测集和训练集一起传才能查泄漏")
    p.add_argument("--report", help="报告 JSON 路径，默认第一个输入旁的 .validate.json")
    p.add_argument("--max-error-rate", type=float, default=0.0, help="行级 error 占比上限，超过则不通过（退出码 1）")
    p.add_argument("--warn-ocr-noise", type=float, default=0.5, help="每 100 字 OCR 噪声命中数超过即记 warning")
    p.add_argument("--clean-out", help="把没有行级 error 的行另存一份（数据集级问题仍需人工处理）")
    p.add_argument("--review-html", help="生成人工抽查页（需 --pdf-root 与 pymupdf）")
    p.add_argument("--pdf-root", help="原始 PDF 根目录，按 meta.file + md5 找原文件")
    p.add_argument("--review-n", type=int, default=30)
    p.add_argument("--review-strategy", choices=("risk", "random"), default="risk",
                   help="risk：按学校轮流、组内优先高风险段；random：纯随机")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--stats", nargs="*", default=[], help="ingest_thesis 产出的 *.stats.json，过批次统计关口")
    p.add_argument("--max-skip-ratio", type=float, default=0.2, help="质量原因整篇跳过的占比上限（不含年份晚于上限）")
    p.add_argument("--max-kept-zero", type=int, default=0, help="未跳过却 0 段入集的篇数上限")
    p.add_argument("--max-unmatched-per-doc", type=int, default=9, help="单篇在原文找不到的段数上限")
    p.add_argument("--max-early-end", type=int, default=0, help="正文终点疑似判早的篇数上限")
    p.add_argument("--max-auto-names-ratio", type=float, default=0.2, help="只靠封面自动抽名（清单未填）的篇数占比上限")
    p.add_argument("--min-section-kinds", type=int, default=4, help="章节种类下限（不含「正文」），且须含方法/实验/结果/结论之一")
    p.add_argument("--selftest", action="store_true")
    args = p.parse_args()
    if args.selftest:
        _selftest()
        return
    if not args.inputs:
        p.error("至少传一个 JSONL")

    report, rows_ok = validate(args.inputs, args)
    if args.stats:
        report["stats_gate"] = check_stats(args.stats, args)
        report["passed"] = report["passed"] and report["stats_gate"]["passed"]
    out = args.report or os.path.splitext(args.inputs[0])[0] + ".validate.json"
    with open(out, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    if args.clean_out:
        with open(args.clean_out, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows_ok)
    if args.review_html:
        if not args.pdf_root:
            p.error("--review-html 需要 --pdf-root")
        n = write_review_html(rows_ok, args.review_html, args.pdf_root, args.review_n, args.seed, args.review_strategy)
        print(f"抽查页 {args.review_html}：{n} 段")
    print(f"{'通过' if report['passed'] else '不通过'}：{report['rows']} 行，行级 error {report['bad_rows']} 行"
          f"（{report['error_rate']:.2%}），error {report['errors']}，数据集级 {report['dataset_errors']}，"
          f"warning {report['warnings']}；"
          + (f"批次统计不达标 {report['stats_gate']['failed']}；" if report.get("stats_gate", {}).get("failed") else "")
          + f"报告 {out}")
    sys.exit(0 if report["passed"] else 1)


if __name__ == "__main__":
    main()
