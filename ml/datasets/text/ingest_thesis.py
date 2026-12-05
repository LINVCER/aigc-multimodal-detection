"""
真实论文 → 人类负样本 / 假阳评测集（eval_real_thesis）
=====================================================

把一批真实学位论文（PDF / DOCX / TXT）解析成段落，按 Java TextProcessor 同一套规则切段、排除非正文，
落成 schema 口径的 JSONL。默认产出 label=0 的评测集，用来回答「规范学术写作被判 AI 的比例是多少」。

用法::

    # 评测集（默认）：所有论文 label=0，split=eval_real_thesis
    python -m ml.datasets.text.ingest_thesis --in raw/thesis --out data/evalsets/eval_real_thesis.jsonl --scenario academic_master

    # 带清单：每篇可指定 scenario / year / 需打码的人名，列名 file,scenario,year,names
    python -m ml.datasets.text.ingest_thesis --in raw/thesis --manifest raw/thesis/manifest.csv --out ...

    # 作训练用人类样本（split 留空，交给 build_dataset --sources custom 划分）
    python -m ml.datasets.text.ingest_thesis --in raw/thesis --out raw/custom/thesis_human.jsonl --as-train

    # 离线自测（不读真实论文）
    python -m ml.datasets.text.ingest_thesis --selftest

红线（使用规范见 docs/design/202612-thesis-data-ingest-guide.md）：
- 论文年份须在 2022 年及以前（ChatGPT 之前）；清单缺年份或年份晚于 --max-year 的文件一律跳过并计数
- 只取正文区间：摘要起、参考文献 / 致谢 / 附录 / 攻读学位期间成果 / 作者简介 / 文末声明止，前后整块排除
- 页眉页脚（校名行、每页重复的章名）按页删除；目录、声明正文、无空格编号与 [J][M] 型参考文献逐段排除
- PII：复用 build_dataset.clean_text（手机 / 邮箱 / 身份证 / 学号），再打码清单 names + 封面自动抽取的姓名；
  两处都拿不到姓名的整篇跳过（--allow-missing-names 放开）
- OCR 噪声（汉字间空格、拆开的数字字母、扫描错字）超过 --max-ocr-noise 的段排除，占比过高的整篇跳过
- doc_id 按文件内容 MD5，内容相同的副本只收一份；清单 file 列可写相对路径，区分同名不同内容的论文
- 中文占比低于 --min-zh-ratio 的段（英文摘要等）排除，原因记 non_chinese
- --max-paras-per-doc 按章节分层随机抽样，不取前 N 段（否则只剩摘要和绪论）
- 数据不入 git；本脚本只在本地跑
"""
from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import json
import logging
import os
import random
import re
import statistics
from collections import Counter, defaultdict

from ml.datasets.text.build_dataset import clean_text
from ml.datasets.text.schema import MAX_CHARS, MIN_CHARS, SCENARIOS, TextSample, content_hash, write_jsonl

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("ingest_thesis")

# ---------------------------------------------------------------------------
# 与 backend TextProcessor 同一套正则（Java → Python 移植，改一处要两边同步）
# 差异：「第三章 方法」这类「章号 + 标题」同一行的写法 Java 版匹配不到，这里放宽允许章号后带 ≤30 字标题
# ---------------------------------------------------------------------------
SECTION_TITLE = re.compile(
    r"^\s*(第[一二三四五六七八九十百千0-9]+[章节篇]\s*\S{0,30}|chapter\s+\d+\s*\S{0,30}|\d+(\.\d+)*\s+\S{1,20}|摘\s*要|abstract|引\s*言|introduction"
    r"|结\s*论|conclusion|讨\s*论|discussion|方\s*法|methods?|背\s*景|background|相关工作|related\s+work|实\s*验|experiments?|结\s*果|results?)\s*$",
    re.I)
CAPTION = re.compile(r"^\s*(图|表|figure|table|fig\.|tab\.|公式|equation|eq\.)\s*\d", re.I)
# 编号后不要求空格（CNKI 抽出的「[262]谢雨萍…」）；全角括号也算
REF_ITEM = re.compile(r"^\s*(\[\d+\]|［\d+］|\(\d+\)|（\d+）)\s*\S")
# GB/T 7714 文献类型标识；一段里出现 2 次以上视为被回流拼在一起的参考文献列表
REF_TYPE = re.compile(r"\[(J|M|D|C|N|R|S|P|A|Z|EB/OL|DB/OL|J/OL|M/OL|C/OL)\]")

# 学位论文特有的前置页：封面字段、声明、授权书、关键词行。整段丢弃，不进任何集
# 声明正文没有标题关键词，靠「本人郑重声明 / 所呈交的学位论文」这类固定句式兜住
FRONT_MATTER = re.compile(
    r"(原创性声明|独创性声明|版权使用授权书|使用授权书|使用授权说明|学位论文作者签名|导师签名|签\s*名[:：]|日\s*期[:：]"
    r"|中图分类号|UDC|密\s*级|学校代码|学\s*号[:：]|指导教师[:：]|申请学位|培养单位|答辩委员会|论文提交日期|论文答辩日期"
    r"|本人郑重声明|所呈交的?学位论文|本人完全了解|学位论文作者完全了解|有权保留并向|学位论文使用授权"
    r"|同意.{0,10}(学校|大学).{0,10}保留|^\s*关键词[:：]|^\s*key\s*words?[:：])",
    re.I | re.M)
TOC_TITLE = re.compile(r"^\s*(目\s*录|contents)\s*$", re.I)
TOC_LINE = re.compile(r"[.…·]{4,}\s*([0-9]+|[IVXLCivxlc]+)\s*$|^\s*\d+(\.\d+)*\s+\S.{0,40}?\s+\d{1,3}\s*$")
PAGE_NO = re.compile(r"^\s*[-—–]?\s*(第\s*)?[0-9ivxlcIVXLC]{1,4}\s*(页)?\s*[-—–]?\s*$")
# 页眉里的校名行，如「重庆大学硕士学位论文」「华东师范大学博士学位论文 3 研究方法」
SCHOOL_HEADER = re.compile(r"^.{0,20}(大学|学院|研究院|研究所).{0,6}(硕士|博士|学士|专业)?.{0,6}学位论文.{0,30}$")

# 正文区间的起点：摘要标题（或「摘要：……」整段），找不到时退到第一章 / 绪论
ABSTRACT_START = re.compile(r"^\s*(中\s*文\s*)?摘\s*要\s*([:：].*)?$", re.S)
CHAPTER_ONE = re.compile(
    r"^\s*(第\s*[一1]\s*章.{0,30}|1\s*[、．.]?\s*(绪\s*论|引\s*言|前\s*言|概\s*述).{0,20}|绪\s*论|引\s*言|前\s*言)\s*$")
# 正文区间的终点：参考文献起往后都是后置部分（附录、成果清单、致谢、作者简介、文末声明）
BACK_MATTER = re.compile(
    r"^\s*(主要)?(参\s*考\s*文\s*献|references?|bibliography|致\s*谢|后\s*记|acknowledge?ments?"
    r"|附\s*录.{0,20}|appendix.{0,20}|攻\s*读.{0,12}学\s*位\s*期\s*间.{0,24}|在\s*(学|读|校)\s*期\s*间.{0,24}"
    r"|.{0,6}(期间|作者).{0,6}(发表|取得).{0,16}|作\s*者\s*简\s*介|个\s*人\s*简\s*历|作\s*者\s*简\s*历"
    r"|学位论文数据集|独创性声明|原创性声明|.{0,10}授权(使用)?(书|说明))\s*$",
    re.I)
# 目录前占全文比例低于该值的后置标题视为目录残留，不触发正文终点
BACK_MATTER_MIN_POS = 0.3
# 段内短标题碎片（「第3章 …」「2.1 …」），不并入后文正文
HEADING_LIKE = re.compile(r"^\s*(第\s*[一二三四五六七八九十百0-9]+\s*[章节篇]|\d+(\.\d+){0,3}[\s、．.]|[一二三四五六七八九十]+[、．.])")
# PDF 物理行里的编号标题（老排版编号后常无空格：「2.2.2游戏教学现状」「一、研究背景」）。
# 比 HEADING_LIKE 严：数字编号后须紧跟汉字 / 字母，避免折行到行首的「3.5%」「2019.」被当成标题
HEADING_LINE = re.compile(
    r"^\s*(第\s*[一二三四五六七八九十百0-9]+\s*[章节篇]|[一二三四五六七八九十]+\s*[、．.]"
    r"|\d+(\.\d+){1,3}(?![\d.%])\s*[一-鿿A-Za-z]|\d+\s*[、．]\s*[一-鿿]|\d+\s+[一-鿿])")
HEADING_PUNCT = re.compile(r"[，。；！？,;]")
# 目录区最多这么多段：老排版目录无点线、正文又被拆成短行时，靠它兜底不让目录区吞掉全文
TOC_MAX_PIECES = 150

# 封面 / 文末声明里的姓名字段；字间允许 OCR 留下的空格，但不跨行。
# 带「姓名 / 签名」的字段冒号可省；裸「作者」「导师」必须带冒号，否则正文「作者指出」会把「指出」当成人名打码
_NAME_ROLE = r"(?:作\s*者|研\s*究\s*生|指\s*导\s*(?:教\s*师|老\s*师)|(?:副|合\s*作)?\s*导\s*师)"
NAME_FIELD = re.compile(
    rf"({_NAME_ROLE}\s*(?:姓\s*名|签\s*名)\s*[:：]?|(?:{_NAME_ROLE}|学\s*位\s*申\s*请\s*人|申\s*请\s*人|[博硕]\s*士\s*生)\s*[:：])"
    r"[ \t　]*((?:[一-鿿][ \t　]?){2,6})")
NAME_CUT = re.compile(r"(教授|副教授|研究员|副研究员|讲师|博士|硕士|高工|高级工程师|专业|学院|学科|日期|职称|单位|方向|签名|年).*$")
NAME_STOP = {"姓名", "签名", "日期", "教授", "专业", "学院", "导师", "作者", "本人"}

# OCR 噪声：汉字之间夹空格、被拆开的数字 / 大写字母、扫描件常见错字
SPACED_CJK = re.compile(r"(?<=[一-鿿]) (?=[一-鿿])")
SPLIT_ALNUM = re.compile(r"(?<![0-9A-Za-z])(\d \d|[A-Z] [A-Z])")
OCR_TYPOS = ("研宄", "屮", "论丈")

SECTION_NORMALIZE = [
    (re.compile(r"摘\s*要|abstract", re.I), "摘要"),
    (re.compile(r"引\s*言|绪\s*论|introduction|背\s*景|background", re.I), "引言"),
    (re.compile(r"相关工作|文献综述|related\s+work|literature", re.I), "相关工作"),
    (re.compile(r"方\s*法|设\s*计|模型|方案|methods?|approach", re.I), "方法"),
    (re.compile(r"实\s*验|实\s*现|experiments?|implementation", re.I), "实验"),
    (re.compile(r"结\s*果|分\s*析|results?|analysis", re.I), "结果"),
    (re.compile(r"讨\s*论|discussion", re.I), "讨论"),
    (re.compile(r"结\s*论|总\s*结|展\s*望|conclusion", re.I), "结论"),
]
SENT_END = "。！？!?."


def normalize_section(title: str) -> str:
    for pat, name in SECTION_NORMALIZE:
        if pat.search(title):
            return name
    return "正文"


# ---------------------------------------------------------------------------
# 文件 → 原始文本
# ---------------------------------------------------------------------------

def extract_pages(path: str) -> list[str]:
    """按页返回文本：PDF 一页一项；TXT 用换页符 \\f 分页（没有则整篇一项）；DOCX 没有页概念，整篇一项。"""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".txt":
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().split("\f")
    if ext == ".docx":
        try:
            import docx  # python-docx
        except ImportError as e:
            raise SystemExit("解析 DOCX 需要 python-docx：pip install python-docx") from e
        d = docx.Document(path)
        # DOCX 自带段落边界，用空行隔开让后面的切段直接按空行走
        return ["\n\n".join(p.text for p in d.paragraphs)]
    if ext == ".pdf":
        try:
            import fitz  # PyMuPDF，版式还原更好
            doc = fitz.open(path)
            return [page.get_text("text") for page in doc]
        except ImportError:
            pass
        try:
            from pypdf import PdfReader
        except ImportError as e:
            raise SystemExit("解析 PDF 需要 pymupdf 或 pypdf：pip install pymupdf") from e
        reader = PdfReader(path)
        return [(page.extract_text() or "") for page in reader.pages]
    raise ValueError(f"不支持的文件类型：{path}")


def file_md5(path: str) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def strip_running_lines(pages: list[str]) -> tuple[list[str], int]:
    """
    删页眉页脚：每页首尾各 2 个非空行里 ≤40 字的短行，去掉数字和空白后记作键；某键在 ≥3 页出现、且前 1~2 页
    的边缘也有它（兼容奇偶页不同页眉），才算页眉页脚删除。章首页前面是上一章，章标题因此保留。
    目录页不参与统计，否则目录里的「第1章 绪论」会让正文章标题被当成页眉删掉。校名页眉行在任何位置都删。
    返回 (新页列表, 删除行数)。
    """
    def key(s: str) -> str:
        return re.sub(r"[\d\s]+", "", s)

    edges: list[dict[int, str]] = []
    counter: Counter = Counter()
    for pg in pages:
        lines = pg.splitlines()
        is_toc = any(TOC_TITLE.match(ln) for ln in lines) or sum(1 for ln in lines if TOC_LINE.search(ln)) >= 3
        idx = [i for i, ln in enumerate(lines) if ln.strip()]
        edge = {} if is_toc else {
            i: key(lines[i]) for i in idx[:2] + idx[-2:] if len(lines[i].strip()) <= 40 and key(lines[i])}
        edges.append(edge)
        counter.update(set(edge.values()))
    running = {k for k, c in counter.items() if c >= 3}
    out: list[str] = []
    removed = 0
    for p, pg in enumerate(pages):
        prev = set(edges[p - 1].values()) if p >= 1 else set()
        if p >= 2:
            prev |= set(edges[p - 2].values())
        kept: list[str] = []
        for i, ln in enumerate(pg.splitlines()):
            s = ln.strip()
            if s and SCHOOL_HEADER.match(s):
                removed += 1
                continue
            k = edges[p].get(i)
            if k and k in running and k in prev:
                removed += 1
                continue
            kept.append(ln)
        out.append("\n".join(kept))
    return out, removed


# ---------------------------------------------------------------------------
# 行 → 段落（PDF 抽出的是物理行，先按版式线索回流成逻辑段）
# ---------------------------------------------------------------------------

def is_heading_line(s: str) -> bool:
    """短、带章节编号、不含句读的物理行视为标题，回流时前后都断开，不粘进正文。"""
    return len(s) <= 30 and HEADING_LINE.match(s) is not None and not HEADING_PUNCT.search(s)


def reflow_lines(text: str) -> str:
    """
    PDF 行回流：句末标点收尾且下一行以缩进 / 标题开头 → 断段；短行（< 0.6 倍中位行宽）收尾 → 断段；
    页码行、目录行直接丢。DOCX / TXT 已有空行分段的，这一步只去页码。
    """
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    lines = [ln for ln in lines if not PAGE_NO.match(ln) and not TOC_LINE.search(ln)]
    widths = [len(ln) for ln in lines if ln.strip()]
    median = statistics.median(widths) if widths else 40
    out: list[str] = []
    buf = ""
    for ln in lines:
        s = ln.strip()
        if not s:
            if buf:
                out.append(buf)
                buf = ""
            continue
        indented = ln.startswith(("　", "  ", "\t"))
        is_title = (SECTION_TITLE.match(s) is not None and len(s) < 40) or is_heading_line(s)
        if buf and (indented or is_title):
            out.append(buf)
            buf = ""
        buf = (buf + s) if buf else s
        short = len(s) < 0.6 * median
        if (short and s[-1:] in SENT_END) or is_title:
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return "\n\n".join(out)


def is_long_body(text: str) -> bool:
    return len(text) >= 60 and re.search(r"[。；！？]", text) is not None


def toc_key(s: str) -> str:
    """目录条目与正文标题的比对键：去掉末尾页码、点线和空白。"""
    s = re.sub(r"[\s.…·]*([0-9]+|[IVXLCivxlc]+)\s*$", "", s)
    return re.sub(r"[\s.…·　]+", "", s)


def toc_zone_end(pieces: list[str], i: int) -> int:
    """
    目录标题在 i，返回目录区终点（不含）：第一个正文长段；或目录里出现过的条目再次出现（即正文章标题，
    老排版目录无点线、正文被拆成短行时只能靠它）；最多 TOC_MAX_PIECES 段。
    """
    seen: set[str] = set()
    stop = min(len(pieces), i + 1 + TOC_MAX_PIECES)
    for j in range(i + 1, stop):
        if is_long_body(pieces[j]):
            return j
        k = toc_key(pieces[j])
        if k in seen:
            return j
        if len(k) >= 2:
            seen.add(k)
    return stop


def body_window(pieces: list[str]) -> tuple[int, int]:
    """
    正文区间 [start, end)：起点是后面紧跟正文长段的摘要 / 第一章标题（目录里的同名条目后面不跟长段）；
    终点是起点之后、且位于全文 BACK_MATTER_MIN_POS 之后的第一个后置标题。目录里的「参考文献」「致谢」
    出现得早，不会触发终点，也就不会把整篇正文判成后置部分。
    """
    start = 0
    for i, p in enumerate(pieces):
        if (ABSTRACT_START.match(p) or (len(p) < 40 and CHAPTER_ONE.match(p))) and \
                (is_long_body(p) or any(is_long_body(q) for q in pieces[i + 1:i + 4])):
            start = i
            break
    # 目录区里的后置条目不能当终点，只靠位置比例挡不住短论文 / 长目录
    toc_end = start
    for i in range(start, len(pieces)):
        if TOC_TITLE.match(pieces[i]):
            toc_end = toc_zone_end(pieces, i)
            break
    end = len(pieces)
    floor = max(start + 1, toc_end, int(len(pieces) * BACK_MATTER_MIN_POS))
    for i in range(floor, len(pieces)):
        if len(pieces[i]) < 40 and BACK_MATTER.match(pieces[i]):
            end = i
            break
    return start, end


def classify(text: str, state: dict) -> tuple[str | None, str]:
    """正文区间内的单段分类：返回 (排除原因或 None, 当前章节)。目录区由 segment_paragraphs 按 toc_zone_end 整块排除。"""
    if TOC_TITLE.match(text):
        return "toc", state["section"]
    if len(text) < 40 and BACK_MATTER.match(text):
        return "toc", state["section"]
    if FRONT_MATTER.search(text):
        return "front_matter", state["section"]
    if len(text) < 30 and (SECTION_TITLE.match(text) or HEADING_LIKE.match(text)):
        state["section"] = normalize_section(text)
        return "sectionTitle", state["section"]
    if CAPTION.search(text):
        return "caption", state["section"]
    if (REF_ITEM.search(text) and len(text) < 300) or len(REF_TYPE.findall(text)) >= 2 \
            or (REF_TYPE.search(text) and len(text) < 300):
        return "reference", state["section"]
    return None, state["section"]


def segment_paragraphs(text: str) -> list[dict]:
    """
    空行分段 → 截正文区间（前置部分 / 后置部分整块排除）→ 区间内逐段分类 → 只把「正文短片段（<30 字）」
    并入其后的正文段 → >800 字按句切到 ≥400。
    与 Java TextProcessor 的差别：Java 先无差别合并短段再分类，会把单独成行的「参考文献」「第三章 方法」
    这类标题并进正文导致漏判；这里先分类再合并，标题与参考文献起始行不会被吞掉。
    """
    pieces = [re.sub(r"[\t ]+", " ", raw).strip() for raw in re.split(r"\n\s*\n", text)]
    pieces = [p for p in pieces if p]
    start, end = body_window(pieces)
    state = {"section": "正文"}
    out: list[dict] = []
    pending = ""   # 待并入下一正文段的短片段
    toc_until = -1
    for idx, p in enumerate(pieces):
        if idx < start or idx >= end:
            out.append({"text": p, "excluded": True, "section": state["section"],
                        "reason": "front_matter" if idx < start else "back_matter"})
            continue
        if TOC_TITLE.match(p):
            toc_until = toc_zone_end(pieces, idx)
        if idx < toc_until:
            out.append({"text": p, "excluded": True, "reason": "toc", "section": state["section"]})
            continue
        reason, section = classify(p, state)
        if reason is not None:
            if pending:
                out.append({"text": pending, "excluded": False, "reason": None, "section": section})
                pending = ""
            out.append({"text": p, "excluded": True, "reason": reason, "section": section})
            continue
        if len(p) < 30:
            pending = (pending + " " + p) if pending else p
            if len(pending) >= 30:
                out.append({"text": pending, "excluded": False, "reason": None, "section": section})
                pending = ""
            continue
        body = (pending + " " + p) if pending else p
        pending = ""
        if len(body) <= 800:
            out.append({"text": body, "excluded": False, "reason": None, "section": section})
            continue
        chunk = ""
        for ch in body:
            chunk += ch
            if ch in "。！？.!?" and len(chunk) >= 400:
                out.append({"text": chunk.strip(), "excluded": False, "reason": None, "section": section})
                chunk = ""
        if chunk.strip():
            out.append({"text": chunk.strip(), "excluded": False, "reason": None, "section": section})
    if pending:
        out.append({"text": pending, "excluded": False, "reason": None, "section": state["section"]})
    return out


# ---------------------------------------------------------------------------
# 清单与打码
# ---------------------------------------------------------------------------

def load_manifest(path: str | None) -> dict[str, dict]:
    if not path:
        return {}
    """file 列可写相对 --in 的路径或文件名；同名文件在清单里出现多次时文件名键作废，只能按相对路径匹配。"""
    rows: dict[str, dict] = {}
    base_count: Counter = Counter()
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            full = (r.get("file") or "").strip().replace("\\", "/")
            if not full:
                continue
            rows[full] = r
            base = full.rsplit("/", 1)[-1]
            base_count[base] += 1
            rows.setdefault(base, r)
    for base, c in base_count.items():
        if c > 1:
            rows.pop(base, None)
            log.warning("清单里有 %d 行同名 %s，只能按相对路径匹配", c, base)
    return rows


def mask_names(text: str, names: list[str]) -> str:
    for n in sorted({x.strip() for x in names if x and len(x.strip()) >= 2}, key=len, reverse=True):
        text = text.replace(n, "[NAME]")
    return text


YEAR_RE = re.compile(r"(19|20)\d{2}")
CJK_RE = re.compile(r"[一-鿿]")
LATIN_RE = re.compile(r"[A-Za-z]")


def parse_year(raw: str | None) -> int | None:
    """从清单 year 列取四位年份，兼容「2021」「2021-06」「2021年」；取不到返回 None。"""
    m = YEAR_RE.search(raw or "")
    return int(m.group(0)) if m else None


def zh_ratio(text: str) -> float:
    """汉字 /（汉字 + 拉丁字母）；数字、公式符号、标点不计入分母，避免理工科正文被误杀。"""
    cjk = len(CJK_RE.findall(text))
    latin = len(LATIN_RE.findall(text))
    return cjk / (cjk + latin) if cjk + latin else 0.0


def sample_by_section(samples: list[TextSample], k: int, seed: int) -> list[TextSample]:
    """
    每篇最多保留 k 段：k 不少于章节数时每章先保 1 段，余额按各章段数比例（最大余数法）分配，章内随机抽。
    随机种子由 seed + doc_id 决定，同一篇重跑结果一致；输出保持原文段落顺序。
    """
    if k <= 0 or len(samples) <= k:
        return samples
    rng = random.Random(f"{seed}:{samples[0].doc_id}")
    by_sec: dict[str, list[int]] = defaultdict(list)
    for i, s in enumerate(samples):
        by_sec[s.meta.get("section") or "正文"].append(i)
    secs = sorted(by_sec, key=lambda x: by_sec[x][0])
    quota = {sec: (1 if k >= len(secs) else 0) for sec in secs}
    rest = k - sum(quota.values())
    pool = {sec: len(by_sec[sec]) - quota[sec] for sec in secs}
    total = sum(pool.values())
    if rest > 0 and total > 0:
        exact = {sec: rest * pool[sec] / total for sec in secs}
        for sec in secs:
            quota[sec] += int(exact[sec])
        left = k - sum(quota.values())
        for sec in sorted(secs, key=lambda x: exact[x] - int(exact[x]), reverse=True):
            if left <= 0:
                break
            if quota[sec] < len(by_sec[sec]):
                quota[sec] += 1
                left -= 1
    picked: list[int] = []
    for sec in secs:
        idx = by_sec[sec]
        picked += rng.sample(idx, min(quota[sec], len(idx)))
    return [samples[i] for i in sorted(picked)]


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def extract_names(text: str) -> list[str]:
    """从封面 / 文末声明的「作者：」「指导教师：」等字段抽姓名；去掉职称和粘连的后续字段名。"""
    names: set[str] = set()
    for m in NAME_FIELD.finditer(text):
        name = NAME_CUT.sub("", re.sub(r"\s+", "", m.group(2)))
        if 2 <= len(name) <= 4 and name not in NAME_STOP:
            names.add(name)
    return sorted(names)


def ocr_noise(text: str) -> float:
    """每 100 字的 OCR 噪声命中数：汉字间空格、拆开的数字 / 大写字母各算 1，扫描错字算 3。"""
    hits = len(SPACED_CJK.findall(text)) + len(SPLIT_ALNUM.findall(text)) + 3 * sum(text.count(t) for t in OCR_TYPOS)
    return hits * 100 / max(len(text), 1)


def build_page_index(pages: list[str]) -> tuple[str, list[int]]:
    """
    各页去掉空白后拼成一串，返回 (串, 每页起始偏移)，用来把段落定位回页码。
    页码行、目录行按 reflow_lines 同一口径剔除，否则跨页段落中间夹着页码会对不上。
    """
    parts: list[str] = []
    starts: list[int] = []
    pos = 0
    for pg in pages:
        starts.append(pos)
        t = "".join(ln for ln in pg.splitlines() if not PAGE_NO.match(ln) and not TOC_LINE.search(ln))
        t = re.sub(r"\s+", "", t)
        parts.append(t)
        pos += len(t)
    return "".join(parts), starts


def locate_pages(text: str, hay: str, starts: list[int], cursor: int) -> tuple[int, int, int] | None:
    """在页索引里找段落原文，返回 (起始页, 结束页, 下次查找起点)，页码从 1 开始；找不到返回 None。"""
    needle = re.sub(r"\s+", "", text)
    if not needle:
        return None
    i = hay.find(needle, cursor)
    if i < 0:
        i = hay.find(needle)
    if i < 0:
        return None
    end = i + len(needle) - 1
    return bisect.bisect_right(starts, i), bisect.bisect_right(starts, end), end + 1


def ingest_file(path: str, meta_row: dict, args: argparse.Namespace, seen: set[str],
                md5: str) -> tuple[list[TextSample], dict]:
    """解析一篇论文；整篇被拦（无姓名可打码 / OCR 噪声过重）时返回空列表，stat["skip"] 记原因。"""
    scenario = (meta_row.get("scenario") or args.scenario).strip()
    if scenario not in SCENARIOS:
        raise SystemExit(f"{path}: scenario {scenario!r} 不在 {SCENARIOS}")
    year = meta_row.get("year")
    fname = os.path.basename(path)
    stat = {"file": fname, "md5": md5, "year": year, "scenario": scenario, "paragraphs": 0, "body": 0, "kept": 0,
            "excluded": Counter(), "short": 0, "dup": 0, "by_section": Counter(), "running_lines": 0,
            "names_source": "", "skip": None}

    pages = extract_pages(path)
    if len(pages) > 1:
        pages, stat["running_lines"] = strip_running_lines(pages)
    is_pdf = path.lower().endswith(".pdf")
    raw = ("\n" if is_pdf else "\n\n").join(pages)
    if is_pdf:
        raw = reflow_lines(raw)
    elif raw.count(chr(10) * 2) < 3:
        # Word 导出的 TXT 常是一行一段、没有空行：按行分段，否则整篇会被当成一段
        raw = (chr(10) * 2).join(raw.splitlines())

    manual = [x for x in re.split(r"[,，;；/ ]+", meta_row.get("names") or "") if x]
    auto = extract_names(raw[:6000] + "\n" + raw[-6000:])
    names = sorted(set(manual) | set(auto))
    stat["names_source"] = "+".join(k for k, v in (("manifest", manual), ("auto", auto)) if v)
    if not names and not args.allow_missing_names:
        stat["skip"] = "no_names"
        return [], stat

    segs = segment_paragraphs(raw)
    stat["paragraphs"] = len(segs)
    doc_id = f"thesis-{md5[:12]}"
    hay, starts = build_page_index(pages)
    cursor = 0
    samples: list[TextSample] = []
    noisy = 0
    for i, m in enumerate(segs):
        if m["excluded"]:
            stat["excluded"][m["reason"]] += 1
            continue
        stat["body"] += 1
        loc = locate_pages(m["text"], hay, starts, cursor)
        if loc is None:
            # 在原文文字层里找不到，说明切段时拼错了（跨块拼接 / 字符被改动），宁可不要
            stat["excluded"]["unmatched"] += 1
            continue
        page_start, page_end, cursor = loc
        text = clean_text(m["text"])
        if ocr_noise(text) > args.max_ocr_noise:
            stat["excluded"]["ocr_noise"] += 1
            noisy += 1
            continue
        text = mask_names(SPACED_CJK.sub("", text), names)
        if zh_ratio(text) < args.min_zh_ratio:
            stat["excluded"]["non_chinese"] += 1
            continue
        if len(text) < MIN_CHARS:
            stat["short"] += 1
            continue
        if len(text) > MAX_CHARS:
            text = text[:MAX_CHARS]
        h = content_hash(text)
        if h in seen:
            stat["dup"] += 1
            continue
        seen.add(h)
        samples.append(TextSample(
            text=text, label=0, scenario=scenario, source="human", augment="none", origin="thesis",
            doc_id=doc_id, split="" if args.as_train else "eval_real_thesis",
            meta={"file": fname, "md5": md5, "page_start": page_start, "page_end": page_end,
                  "section": m["section"], "para_idx": i, "year": parse_year(year),
                  "school": (meta_row.get("school") or "").strip() or None},
        ))
        stat["by_section"][m["section"]] += 1
    n_para = stat["paragraphs"]
    stat["exclude_ratio"] = round(sum(stat["excluded"].values()) / n_para, 3) if n_para else 1.0
    stat["back_matter_ratio"] = round(stat["excluded"]["back_matter"] / n_para, 3) if n_para else 0.0
    # 正文终点判早时，后半篇正文整段被当成后置部分排除，不会污染数据但会丢正文，交给批次关口拦
    stat["suspect_early_end"] = stat["back_matter_ratio"] >= args.warn_back_matter_ratio
    if stat["body"] and noisy / stat["body"] >= args.max_doc_noise_ratio:
        # 噪声段占比过高说明整篇是扫描 / OCR 文本层，剩下的段也带伪影，整篇不收
        stat["skip"] = "ocr_noisy"
        return [], stat
    if stat["exclude_ratio"] >= args.max_doc_exclude_ratio:
        # 几乎全被排除：扫描件、解析失败或正文区间判错，剩下的零星段不可信
        stat["skip"] = "over_excluded"
        return [], stat
    stat["kept"] = len(samples)
    return samples, stat


def _selftest() -> None:
    """离线自测：按试点抽查暴露的问题造反例论文，走完整入库链路逐条断言。"""
    import sys
    import tempfile

    assert parse_year("2021") == 2021 and parse_year("2021-06") == 2021 and parse_year("2019年") == 2019
    assert parse_year("") is None and parse_year(None) is None and parse_year("未知") is None
    assert zh_ratio("本文提出一种基于注意力机制的方法") == 1.0
    assert zh_ratio("This paper proposes a novel attention-based method.") == 0.0
    assert zh_ratio("采用 ResNet-50 作为骨干网络，学习率设为 0.001，训练 100 轮后在验证集上取得最优结果。") > 0.5
    assert extract_names("作 者：张 三\n指导教师：李四 教授\n学科专业：交通工程") == ["张三", "李四"]
    assert extract_names("作者指出该方法有效。导师认为可行。") == [], "裸「作者」无冒号不应抽名"
    assert classify("[262]谢雨萍. 城市路网建模[J]. 系统工程, 2018.", {"section": "正文"})[0] == "reference"
    assert ocr_noise("研 宄 结 果 表 明 该 方 法 在 5 0 个 路 网 上 有 效") > 1.0
    assert ocr_noise("研究结果表明该方法在 50 个路网上有效，平均误差降低 12.5%。") == 0
    # 短论文：目录里的「参考文献」落在全文 30% 之后，也不能当正文终点
    long_para = "本文围绕城市交通流量预测问题构建模型，并在多个真实路网上进行了验证，结果表明方法有效。" * 2
    short_doc = ["摘 要", long_para, "目 录", "第1章 绪论", "参考文献", "致 谢", "第1章 绪论", long_para, long_para,
                 "参考文献", "[1]李四. 交通预测[J]. 交通学报, 2019."]
    assert body_window(short_doc) == (0, 9), body_window(short_doc)

    # 老 CNKI 排版 ①：编号标题无空格、无缩进，和前后正文行粘连
    w = "幼儿园游戏教学是学前教育的重要组成部分，对幼儿身心发展具有重要意义"
    flowed = reflow_lines("\n".join([
        w + "，", "本研究据此展开调查与分析。", "2.2.2游戏教学的现状", w + "，", "教师普遍重视游戏活动的组织。",
        "一、研究背景", w + "。", "第三章 幼儿园 游戏教学", w + "，", "3.5%的教师认为课时不足。"]))
    paras = flowed.split("\n\n")
    for h in ("2.2.2游戏教学的现状", "一、研究背景", "第三章 幼儿园 游戏教学"):
        assert h in paras, f"编号标题没有独立成段：{h} → {paras}"
    assert any(p.endswith("3.5%的教师认为课时不足。") and len(p) > 30 for p in paras), "行首「3.5%」被误当成标题"

    # 老 CNKI 排版 ②：目录无点线，正文被拆成一行一段（都不是 ≥60 字的长段），目录区不能吞掉全文
    line = "本章介绍幼儿园游戏教学的研究背景与研究意义，"
    toc_doc = (["摘 要", long_para, "目 录"]
               + ["第一章 绪论 1", "1.1 研究背景 1", "第二章 研究方法 5", "参考文献 30", "致 谢 33"]
               + ["第一章 绪论", "1.1 研究背景"] + [f"{line}第{i}行内容。" for i in range(20)]
               + ["第二章 研究方法"] + [f"{line}第{i}行内容。" for i in range(20)]
               + ["参考文献", "[1]李四. 游戏教学[J]. 学前教育研究, 2015.", "致 谢", "感谢导师的悉心指导。"])
    segs = segment_paragraphs("\n\n".join(toc_doc))
    toc_n = sum(1 for s in segs if s.get("reason") == "toc")
    body_n = sum(1 for s in segs if not s["excluded"])
    assert toc_n == 6 and body_n >= 20, (toc_n, body_n, Counter(s.get("reason") for s in segs))
    assert not any("感谢" in s["text"] for s in segs if not s["excluded"]), "目录区终点判错导致致谢漏进正文"

    body = "本研究围绕城市交通流量预测问题展开系统分析，结合历史观测数据与多源外部因素构建预测模型，并在多个真实路网上验证了方法的有效性与稳定性。" * 2
    chapters = [("第1章 绪论", "引言"), ("第2章 研究方法", "方法"), ("第3章 实验分析", "实验"), ("第4章 结论与展望", "结论")]
    header = "某某大学硕士学位论文"

    def page(*items: str) -> str:
        return "\n\n".join(items)

    def build(cover_names: bool, noisy: bool, tail: str = "", early_end: bool = False) -> str:
        text = (lambda t: " ".join(t)) if noisy else (lambda t: t)
        pages = [page("某某大学", "硕士学位论文", "城市交通流量预测方法研究",
                      *(["作 者：张 三", "指导教师：李四 教授"] if cover_names else []), "学科专业：交通工程"),
                 page("学位论文原创性声明",
                      "本人郑重声明：所呈交的学位论文是本人在导师指导下独立进行研究工作所取得的成果。除文中已经注明引用的内容外，本论文不包含任何其他个人或集体已经发表的作品。",
                      "学位论文版权使用授权书",
                      "本学位论文作者完全了解学校有关保留、使用学位论文的规定，同意学校保留并向国家有关部门或机构送交论文的复印件和电子版。"),
                 page("摘 要", text("本文针对城市交通流量预测问题，张三提出一种融合多源数据的预测方法。" + body)),
                 page("Abstract", "This thesis studies traffic flow prediction with deep learning models and evaluates them on real road networks."),
                 page("目 录", *[c for c, _ in chapters], "参考文献", "攻读硕士学位期间发表的论文", "致 谢")]
        for ci, (title, sec) in enumerate(chapters):
            for pi in range(3):
                paras = [text(f"{sec}第{pi}页第{j}段，张三指出：{body}") for j in range(4)]
                if (ci, pi) == (1, 1):
                    paras.append("[262]谢雨萍. 城市路网建模[J]. 系统工程, 2018.")
                if (ci, pi) == (2, 1):
                    paras.append("研 宄 结 果 表 明 ， 该 方 法 在 5 0 个 路 网 上 的 B EI 指 标 均 优 于 基 线 方 法 ， 平 均 误 差 下 降 明 显 。")
                # 正文中途冒出一行「参考文献」（如章末小节标题），终点会被判早
                extra = ["参考文献"] if early_end and (ci, pi) == (1, 0) else []
                pages.append(page(header, *extra, title, *paras))
        pages.append(page(header, "参考文献", "[1]李四. 交通流量预测综述[J]. 交通学报, 2019.",
                          "王五. 深度学习[M]. 北京: 科学出版社, 2017. 赵六. 图网络[J]. 计算机学报, 2020."))
        pages.append(page(header, "攻读硕士学位期间发表的论文",
                          "张三，李四，王五，赵六。基于图网络的城市交通流量预测方法研究，交通运输系统工程与信息，二〇二一年第三期，共十二页，已正式发表。"))
        pages.append(page(header, "致 谢",
                          "感谢导师李四教授三年来的悉心指导，感谢王五、赵六同学在实验中的帮助，感谢家人的理解与支持，三年时光转瞬即逝，在此一并致以诚挚的谢意。"))
        return "\f".join(pages) + tail

    with tempfile.TemporaryDirectory() as d:
        src = os.path.join(d, "thesis")
        os.makedirs(src)
        files = {"a_ok.txt": build(True, False), "b_copy.txt": build(True, False),
                 "late.txt": build(True, False, "\n\n晚"), "noyear.txt": build(True, False, "\n\n缺"),
                 "nonames.txt": build(False, False, "\n\n无"), "noisy.txt": build(True, True),
                 "early.txt": build(True, False, "\n\n早", early_end=True),
                 # 正文几乎全是英文：只剩摘要一段可用，应按排除率整篇拦
                 "english.txt": "\f".join([page("作 者：张 三", "指导教师：李四 教授"), page("摘 要", body),
                                           page("第1章 Introduction", *[
                                               f"Paragraph {j} studies traffic flow prediction on real road networks "
                                               "and compares graph neural networks with classical statistical baselines."
                                               for j in range(40)])])}
        for fname, content in files.items():
            with open(os.path.join(src, fname), "w", encoding="utf-8") as f:
                f.write(content)
        manifest = os.path.join(d, "manifest.csv")
        with open(manifest, "w", encoding="utf-8") as f:
            f.write("file,scenario,year,names\n"
                    "a_ok.txt,academic_master,2021-06,\nb_copy.txt,academic_master,2021,\n"
                    "late.txt,academic_master,2023,\nnoyear.txt,academic_master,,\n"
                    "nonames.txt,academic_master,2020,\nnoisy.txt,academic_master,2020,张三\n"
                    "early.txt,academic_master,2020,\nenglish.txt,academic_master,2020,\n")
        out = os.path.join(d, "out.jsonl")
        argv = sys.argv
        sys.argv = ["ingest_thesis", "--in", src, "--manifest", manifest, "--out", out, "--max-paras-per-doc", "10"]
        try:
            main()
        finally:
            sys.argv = argv
        with open(os.path.splitext(out)[0] + ".stats.json", encoding="utf-8") as f:
            st = json.load(f)
        with open(out, encoding="utf-8") as f:
            rows = [json.loads(x) for x in f if x.strip()]

    assert (st["files"], st["skipped_dup_file"], st["skipped_year"], st["skipped_no_year"],
            st["skipped_no_names"], st["skipped_ocr_noisy"], st["skipped_over_excluded"]) == (2, 1, 1, 1, 1, 1, 1), st
    per = {x["file"]: x for x in st["per_file"]}
    ok = per["a_ok.txt"]
    assert ok["names_source"] == "auto" and ok["running_lines"] >= 12, ok
    assert ok["exclude_ratio"] < 0.5 and not ok["suspect_early_end"], ok
    assert per["english.txt"]["skip"] == "over_excluded" and per["english.txt"]["exclude_ratio"] >= 0.9, per["english.txt"]
    assert st["suspect_early_end"] == ["early.txt"] and per["early.txt"]["skip"] is None, per["early.txt"]
    assert ok["excluded"].get("ocr_noise") == 1 and ok["excluded"].get("non_chinese") == 1, ok["excluded"]
    assert ok["excluded"].get("reference") == 1, ok["excluded"]
    assert len(rows) == 10, len(rows)
    assert all(r["doc_id"] == "thesis-" + ok["md5"][:12] for r in rows)
    joined = "\n".join(r["text"] for r in rows)
    for bad in ("张三", "李四", "王五", "赵六", "郑重声明", "授权", "谢雨萍", "[J]", "致谢", "攻读", "学位论文", "第3章", "宄", "thesis"):
        assert bad not in joined, f"不该入库的内容混进正文：{bad}"
    secs = Counter(r["meta"]["section"] for r in rows)
    assert set(secs) == {"摘要", "引言", "方法", "实验", "结论"}, f"章节归属或分层抽样有误：{secs}"
    # 页码回溯：封面 1、声明 2、摘要 3、英文摘要 4、目录 5，第 ci 章第 pi 页 = 6 + ci*3 + pi
    for r in rows:
        m = r["meta"]
        assert m["md5"] == ok["md5"] and m["year"] == 2021 and m["page_start"] <= m["page_end"], m
        hit = re.match(r"(引言|方法|实验|结论)第(\d)页", r["text"])
        if hit:
            ci = [s for _, s in chapters].index(hit.group(1))
            assert m["page_start"] == m["page_end"] == 6 + ci * 3 + int(hit.group(2)), (m, r["text"][:12])
        else:
            assert m["section"] == "摘要" and m["page_start"] == 3, m
    print(f"ingest_thesis selftest ok：{len(rows)} 段，章节分布 {dict(secs)}，整篇拦截 6 篇（重复 / 年份×2 / 无姓名 / OCR / 排除率），"
          f"终点判早标记 {st['suspect_early_end']}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--in", dest="inp", help="论文目录（递归扫 pdf / docx / txt）")
    p.add_argument("--out", help="输出 jsonl")
    p.add_argument("--manifest", default=None, help="CSV：file,scenario,year,names；缺省全部用 --scenario")
    p.add_argument("--scenario", default="academic_master", help="清单未指定时的默认场景")
    p.add_argument("--max-year", type=int, default=2022, help="超过该年份的论文跳过（ChatGPT 之后不能当纯人类样本）")
    p.add_argument("--as-train", action="store_true", help="split 留空作训练用人类样本，而不是评测集")
    p.add_argument("--max-paras-per-doc", type=int, default=0,
                   help="每篇最多保留段数，按章节分层随机抽；0 不限（防长论文淹没统计）")
    p.add_argument("--seed", type=int, default=42, help="分层抽样随机种子")
    p.add_argument("--min-zh-ratio", type=float, default=0.5,
                   help="汉字 /（汉字 + 拉丁字母）低于该值的段排除，挡掉英文摘要")
    p.add_argument("--allow-missing-year", action="store_true",
                   help="允许清单没有年份的论文入库（默认跳过：无法确认写于 ChatGPT 之前）")
    p.add_argument("--allow-missing-names", action="store_true",
                   help="清单和封面都拿不到姓名时仍入库（默认整篇跳过：无法打码）")
    p.add_argument("--max-ocr-noise", type=float, default=1.0,
                   help="每 100 字 OCR 噪声命中数超过该值的段排除")
    p.add_argument("--max-doc-noise-ratio", type=float, default=0.3,
                   help="OCR 噪声段占正文段比例达到该值时整篇跳过")
    p.add_argument("--max-doc-exclude-ratio", type=float, default=0.9,
                   help="排除段占全篇段数比例达到该值时整篇跳过")
    p.add_argument("--warn-back-matter-ratio", type=float, default=0.5,
                   help="back_matter 段占全篇比例达到该值时标 suspect_early_end（正文终点疑似判早）")
    p.add_argument("--selftest", action="store_true", help="离线自测，不读真实论文")
    args = p.parse_args()
    if args.selftest:
        _selftest()
        return
    if not args.inp or not args.out:
        p.error("--in 与 --out 必填")

    manifest = load_manifest(args.manifest)
    files = sorted(
        os.path.join(r, f) for r, _, fs in os.walk(args.inp) for f in fs
        if f.lower().endswith((".pdf", ".docx", ".txt")) and not f.startswith(("~$", "."))
    )
    if not files:
        raise SystemExit(f"{args.inp} 下没有 pdf / docx / txt")

    seen: set[str] = set()
    seen_md5: dict[str, str] = {}
    all_samples: list[TextSample] = []
    stats: list[dict] = []
    skipped_year = 0
    skipped_no_year = 0
    skipped_dup_file = 0
    skipped_by: Counter = Counter()
    for path in files:
        rel = os.path.relpath(path, args.inp).replace(os.sep, "/")
        row = manifest.get(rel) or manifest.get(os.path.basename(path), {})
        md5 = file_md5(path)
        if md5 in seen_md5:
            skipped_dup_file += 1
            log.info("跳过 %s：与 %s 内容相同", rel, seen_md5[md5])
            continue
        seen_md5[md5] = rel
        year = parse_year(row.get("year"))
        if year is None and not args.allow_missing_year:
            skipped_no_year += 1
            log.warning("跳过 %s：清单里没有年份，无法确认写于 ChatGPT 之前", os.path.basename(path))
            continue
        if year is not None and year > args.max_year:
            skipped_year += 1
            log.warning("跳过 %s：年份 %s 晚于 %d", os.path.basename(path), year, args.max_year)
            continue
        try:
            samples, st = ingest_file(path, row, args, seen, md5)
        except Exception as e:
            log.error("解析失败 %s: %s", path, e)
            continue
        if st["skip"]:
            skipped_by[st["skip"]] += 1
            log.warning("跳过 %s：%s", rel, {"no_names": "清单和封面都没有可打码的姓名",
                                             "ocr_noisy": "OCR 噪声段占比过高",
                                             "over_excluded": "排除段占比过高"}[st["skip"]])
        if args.max_paras_per_doc and len(samples) > args.max_paras_per_doc:
            samples = sample_by_section(samples, args.max_paras_per_doc, args.seed)
            st["kept"] = len(samples)
            st["by_section"] = Counter(s.meta.get("section") for s in samples)
        all_samples.extend(samples)
        st["excluded"] = dict(st["excluded"])
        st["by_section"] = dict(st["by_section"])
        stats.append(st)
        log.info("%-40s 段 %4d · 正文 %4d · 入集 %4d · 排除 %s", st["file"][:40], st["paragraphs"], st["body"], st["kept"], st["excluded"])

    if not all_samples:
        raise SystemExit("一条样本都没产出，检查解析与排除规则")
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    n = write_jsonl(args.out, all_samples)
    summary = {
        "files": len(stats) - sum(skipped_by.values()), "skipped_year": skipped_year,
        "skipped_no_year": skipped_no_year, "skipped_dup_file": skipped_dup_file,
        "skipped_no_names": skipped_by["no_names"], "skipped_ocr_noisy": skipped_by["ocr_noisy"],
        "skipped_over_excluded": skipped_by["over_excluded"], "samples": n, "as_train": args.as_train,
        "suspect_early_end": [s["file"] for s in stats if s.get("suspect_early_end")],
        "by_section": dict(sum((Counter(s["by_section"]) for s in stats), Counter())),
        "by_scenario": dict(Counter(s.scenario for s in all_samples)),
        "docs_without_manifest_year": sum(1 for s in stats if not s["year"]),
        "per_file": stats,
    }
    with open(os.path.splitext(args.out)[0] + ".stats.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    log.info("写入 %s：%d 篇 → %d 段；分章节 %s", args.out, summary["files"], n, summary["by_section"])
    if summary["docs_without_manifest_year"]:
        log.warning("%d 篇没有年份信息，无法确认是否 ChatGPT 之前；请补 manifest 的 year 列", summary["docs_without_manifest_year"])
    if n < 1000:
        log.warning("只有 %d 段，FPR 估计的置信区间会很宽；建议 ≥ 300 篇 / 2 万段", n)


if __name__ == "__main__":
    main()
