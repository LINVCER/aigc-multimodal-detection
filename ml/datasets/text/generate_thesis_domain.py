"""
论文域 AI 文本生成（L2）
========================

读种子（L0 真实论文 / CSL 的标题或首段）→ 角色化 prompt → OpenAI 兼容 LLM 生成 → 写 schema JSONL。
对齐 dataset-build-plan §3.3：每种子 2 温度 × 3 任务（续写 / 按标题写摘要 / 按要素写引言·结论），
label=1，source=模型家族，origin=custom，doc_id 继承种子（切分时同 split，杜绝泄漏）。

并发请求（--workers），接口持续失败会熔断。每条结果入库前清洗：去开头套话、小标题、结尾客套话、Markdown，
多段合并成单段，截到最后一个完整句；拒答、列表体、照抄种子、中文占比低、过短、重复的不收，写进 <out>.rejects.jsonl 供抽检。
真人样本是单段、无套话的，这些痕迹留在 AI 样本里，检测器会学成「认格式」而不是「认文风」。

一模型一次跑（多家族 = 换 PARAPHRASE_MODEL/--model 多跑几次，可同时起多个进程写不同 out），append 断点续跑，复用 paraphrase_augment 的 env 约定::

    PARAPHRASE_BASE_URL  例 https://dashscope.aliyuncs.com/compatible-mode/v1
    PARAPHRASE_API_KEY / OPENAI_API_KEY
    PARAPHRASE_MODEL     例 qwen-plus / deepseek-chat

用法::

    python -m ml.datasets.text.generate_thesis_domain --seeds data/train.jsonl \
        --out data/gen/qwen.jsonl --engine llm --model qwen-plus --temps 0.7,1.0 --n 2000 --workers 16
    python -m ml.datasets.text.generate_thesis_domain --selftest     # 离线 stub，不联网
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import time
from collections import Counter

from ml.common.constants import MAX_CHARS, MIN_CHARS
from ml.datasets.text.llm_pool import CircuitOpen, bounded_map
from ml.datasets.text.schema import SCENARIOS, TextSample, content_hash, iter_jsonl, normalize_source, normalize_spaces

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("generate_thesis")

# 场景 → 角色措辞（prompt 用）
_SCENARIO_ROLE = {
    "academic_bachelor": "本科毕业论文作者", "academic_master": "硕士研究生", "academic_phd": "博士研究生",
    "job_report": "行业分析师", "self_media": "公众号作者", "other": "作者",
}
# 三任务 prompt：{role} {seed} 填充；禁抄原文、控长度 300~600 字
PROMPTS = {
    "continue": "你是一名{role}。请承接下面这段论文开头，续写 300~600 字正文，保持学术语体，"
                "不要照抄给定文字，只输出续写内容：\n\n{seed}",
    "abstract": "你是一名{role}。请以《{seed}》为题，写一段 300~600 字的中文论文摘要，"
                "包含研究背景、方法、结论，只输出摘要正文：",
    "intro": "你是一名{role}。研究主题：{seed}。请写一段 300~600 字的引言或结论，"
             "论证层次清晰、学术规范，只输出正文：",
}
TASKS = tuple(PROMPTS.keys())
_SENT_END = re.compile(r"[。！？!?…]”?")
_ZH = re.compile(r"[一-鿿]")
_LATIN = re.compile(r"[A-Za-z]")

# 模型套话、Markdown、列表：真人论文段落没有这些，留着会让检测器学到捷径而不是文风
_PREAMBLE = re.compile(r"^(好的|当然|没问题|以下是|下面是|这是|根据您|为您|按照您)[^。！？\n]{0,40}?[:：]\s*")
_LABEL = re.compile(r"^[#*\s]*(摘要|引言|结论|正文|续写|续写内容|绪论|前言)[*\s]*[:：]?[*\s]*(?=\S)")
_POSTSCRIPT = re.compile(r"^(希望|如需|如果您|如有|以上(内容|是)|注[:：]|备注|（注|\(注)")
_HEADING = re.compile(r"^\s*(#{1,6}\s|\*\*[^*]{1,30}\*\*\s*$|《[^》]{1,60}》\s*$|第[一二三四五六七八九十\d]+[章节]\s)")
_LIST_ITEM = re.compile(r"^\s*([-*•]\s|\d{1,2}[.、)）]\s*|[（(]\d{1,2}[)）]|[一二三四五六七八九十]、)")
_REFUSAL = re.compile(r"^(抱歉|对不起|很抱歉|非常抱歉)|我(无法|不能)(为您)?(提供|完成|生成|撰写)|(作为|我是)(一个|一名)?\s*(AI|人工智能|语言模型|大模型)")
SEED_COPY_CHARS = 20


def clean_generated(text: str, seed: str) -> tuple[str | None, str]:
    """
    清洗并校验一条生成结果，返回 (正文, 不合格原因)；正文为 None 表示丢弃。
    去掉开头套话、小标题、结尾客套话和 Markdown 标记，多段合并成一段（真人样本是单段），中文两侧空格按人写入库同一规则删掉，截到最后一个完整句；
    拒绝：拒答、列表体、照抄种子、中文占比低、截完过短。
    """
    text = (text or "").strip()
    if _REFUSAL.search(text[:80]):
        return None, "refusal"
    lines = [x.strip() for x in text.splitlines() if x.strip()]
    if sum(bool(_LIST_ITEM.match(x)) for x in lines) >= 2:
        return None, "list"
    if lines:
        lines[0] = _PREAMBLE.sub("", lines[0])
    lines = [x for x in lines if x and not _HEADING.match(x)]
    if lines:
        lines[0] = _LABEL.sub("", lines[0])
    while lines and _POSTSCRIPT.match(lines[-1]):
        lines.pop()
    text = "".join(lines).replace("**", "").replace("__", "")
    # 不含英文字母时空白全删；含英文时英文词间留一个空格，中文两侧空格与人写入库同口径删掉（否则空格成捷径）
    text = re.sub(r"\s+", "", text) if not _LATIN.search(text) else normalize_spaces(re.sub(r"\s+", " ", text))
    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS]
    ends = list(_SENT_END.finditer(text))
    if not ends:
        return None, "no_sentence_end"
    text = text[:ends[-1].end()]
    if len(text) < MIN_CHARS:
        return None, "too_short"
    zh, latin = len(_ZH.findall(text)), len(_LATIN.findall(text))
    # 与人类样本入库的 --min-zh-ratio 默认值一致，两边过滤口径不同会给检测器留捷径
    if zh / max(zh + latin, 1) < 0.5:
        return None, "non_chinese"
    seed = re.sub(r"\s+", "", seed or "")
    if any(seed[i:i + SEED_COPY_CHARS] in text for i in range(max(0, len(seed) - SEED_COPY_CHARS + 1))):
        return None, "copy_seed"
    return text, ""


class GenEngine:
    """OpenAI 兼容生成客户端；env 约定与 paraphrase_augment 一致。"""

    def __init__(self, model: str | None = None, temperature: float = 0.8, max_retries: int = 4, timeout: float = 90.0):
        from openai import OpenAI   # 延迟 import，stub 不需要
        self.model = model or os.getenv("PARAPHRASE_MODEL", "qwen-plus")
        self.client = OpenAI(base_url=os.getenv("PARAPHRASE_BASE_URL"),
                             api_key=os.getenv("PARAPHRASE_API_KEY") or os.getenv("OPENAI_API_KEY"), timeout=timeout)
        self.temperature = temperature
        self.max_retries = max_retries

    @property
    def family(self) -> str:
        return normalize_source(self.model)

    def generate(self, prompt: str) -> str:
        delay = 1.5
        for attempt in range(self.max_retries):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model, temperature=self.temperature,
                    messages=[{"role": "user", "content": prompt}])
                return (resp.choices[0].message.content or "").strip().strip("「」\"' \n")
            except Exception as e:
                if attempt == self.max_retries - 1:
                    raise
                log.warning("LLM 生成失败（%s），%.1fs 后重试", e, delay)
                # 加抖动：并发线程同时被限流时错开重试，不会一起再撞一次
                time.sleep(delay * random.uniform(0.5, 1.5))
                delay *= 2
        return ""


class StubEngine:
    """离线兜底：由种子模板化拼出 ≥MIN_CHARS 的伪文本，仅供 --selftest 跑通管线，不产真数据。"""

    family = "other"
    model = "stub"
    POOL = ("本研究在既有文献基础上进一步展开，系统梳理了相关变量并提出可检验的假设。",
            "通过规范的实证设计获取数据，层层递进地分析了影响机制与因果路径。",
            "研究结果表明，所提出的方法在多个指标上均优于对照组，具有一定推广价值。",
            "进一步的稳健性检验排除了样本选择偏差与遗漏变量的干扰。",
            "最后，本文讨论了研究局限，并对后续工作的方向提出了建议。",
            "在理论层面，本文拓展了相关领域的分析框架，丰富了既有研究的解释维度。")

    def __init__(self, seed: int = 42):
        self.seed = seed

    def generate(self, prompt: str) -> str:
        # 每次调用按 prompt 单独建随机源：线程安全，同一 prompt 结果可复现
        rng = random.Random(f"{self.seed}|{prompt}")
        return "好的，以下是正文：\n\n" + "".join(rng.choice(self.POOL) for _ in range(8))


def _seed_text(s: TextSample) -> str:
    """取种子：优先 meta.title，否则正文前 60 字。"""
    title = (s.meta or {}).get("title") if isinstance(s.meta, dict) else None
    return (title or s.text[:60]).strip()


def _doc_id(seed: TextSample, task: str, temp: float) -> str:
    return f"{seed.doc_id}-gen-{task}-{int(temp * 10)}"


def _emit(seed: TextSample, task: str, temp: float, text: str, family: str, model: str) -> TextSample:
    scenario = seed.scenario if seed.scenario in SCENARIOS else "other"
    return TextSample(text=text, label=1, scenario=scenario, source=family, augment="none",
                      origin="custom", doc_id=_doc_id(seed, task, temp), split=seed.split,
                      meta={"seed_doc_id": seed.doc_id, "task": task, "temp": temp, "model": model})


def _jobs(seeds: list[TextSample], temps: list[float], done: set[str]):
    """展开 种子 × 温度 × 任务，跳过已产出的 doc_id。"""
    for seed in seeds:
        for temp in temps:
            for task in TASKS:
                if _doc_id(seed, task, temp) not in done:
                    yield seed, temp, task


def run(args) -> Counter:
    """
    并发生成：工作线程只调接口（llm_pool.bounded_map），清洗、校验、去重、写文件都在主线程。
    不合格的写进 <out>.rejects.jsonl 供抽检；接口持续失败会熔断，处理好后 --resume 按 doc_id 续跑（不合格的会重新生成）。
    @param args 命令行参数
    @return 各结果计数
    """
    seeds = [s for s in iter_jsonl(args.seeds) if s.label == 0][: args.n]
    temps = [float(t) for t in args.temps.split(",") if t.strip()]
    done: set[str] = set()
    seen: set[str] = set()
    if args.resume and os.path.exists(args.out):
        for s in iter_jsonl(args.out):
            done.add(s.doc_id)
            seen.add(content_hash(s.text))
        log.info("续跑：已存在 %d 条", len(done))
    # 每个温度一个客户端，线程间共享（OpenAI 客户端线程安全）
    engines = {t: StubEngine(int(t * 10)) if args.engine == "stub" else GenEngine(model=args.model, temperature=t)
               for t in temps}
    total = len(seeds) * len(temps) * len(TASKS) - len(done)

    def call(job: tuple) -> str:
        seed, temp, task = job
        role = _SCENARIO_ROLE.get(seed.scenario, "作者")
        return engines[temp].generate(PROMPTS[task].format(role=role, seed=_seed_text(seed)))

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    rejects = os.path.splitext(args.out)[0] + ".rejects.jsonl"
    cnt: Counter = Counter()
    with open(args.out, "a", encoding="utf-8") as f, open(rejects, "a", encoding="utf-8") as fr:
        try:
            for (seed, temp, task), reply, exc in bounded_map(call, _jobs(seeds, temps, done), args.workers):
                if exc is not None:
                    cnt["api_error"] += 1
                    log.warning("生成失败 doc=%s task=%s: %s", seed.doc_id, task, exc)
                    continue
                text, reason = clean_generated(reply, _seed_text(seed))
                if text and content_hash(text) in seen:
                    text, reason = None, "duplicate"
                eng = engines[temp]
                if text is None:
                    cnt[reason] += 1
                    fr.write(json.dumps({"doc_id": _doc_id(seed, task, temp), "model": eng.model, "reason": reason,
                                         "text": reply}, ensure_ascii=False) + "\n")
                else:
                    seen.add(content_hash(text))
                    f.write(_emit(seed, task, temp, text, eng.family, eng.model).to_json() + "\n")
                    cnt["ok"] += 1
                n = sum(cnt.values())
                if n % 500 == 0:
                    f.flush()
                    fr.flush()
                    log.info("进度 %d/%d：%s", n, total, dict(cnt))
        except CircuitOpen as e:
            log.error("%s", e)
            cnt["circuit_open"] = 1
    n = sum(v for k, v in cnt.items() if k != "circuit_open")
    bad = n - cnt["ok"] - cnt["api_error"]
    if n and bad / n > 0.2:
        # 不合格率高通常是 prompt 或模型不对路（爱写列表、爱加套话），先看 rejects 再决定是否继续跑这个模型
        log.warning("不合格率 %.0f%% 偏高，先抽看 %s", 100 * bad / n, rejects)
    log.info("生成完成：%s → %s；不合格见 %s", dict(cnt), args.out, rejects)
    return cnt


def _selftest() -> None:
    """清洗规则逐条命中；stub 并发生成无重复、无套话、单段、以句末标点结尾；续跑补齐。"""
    import io
    import tempfile

    body = "本研究在既有文献基础上进一步展开，系统梳理了相关变量并提出可检验的假设。" * 6
    seed = "数字媒介使用对城市青年社会资本的影响研究"
    nl = "\n"
    # 原始回复 → (期望正文, 期望原因)；期望正文为 None 时只核对原因
    cases = [
        ("好的，以下是续写内容：" + nl + nl + body, body, ""),
        ("**引言**" + nl + body + nl + nl + body[:20] + "。" + nl + "希望以上内容对您有帮助！", body + body[:20] + "。", ""),
        ("摘要：" + body, body, ""),
        (body + "研究发现，数字媒介的使用强度与", body, ""),
        ("抱歉，我无法完成这个请求。" + body, None, "refusal"),
        ("1. 研究背景" + nl + "2. 研究方法" + nl + body, None, "list"),
        ("数字媒介使用对城市青年社会资本的影响研究表明，" + body, None, "copy_seed"),
        ("This study explores the impact of digital media usage on social capital among urban youth. " * 3 + "。",
         None, "non_chinese"),
        ("现有方法无法提供可靠估计，" + body, "现有方法无法提供可靠估计，" + body, ""),
        ("基于BERT与LSTM的模型在GPU上训练，" + body, "基于BERT与LSTM的模型在GPU上训练，" + body, ""),
        # 大模型常在中英文之间加空格，按人写入库同一规则删掉；英文词之间的空格保留
        ("基于 BERT 与 LSTM 的模型在 GPU 上训练， " + body, "基于BERT与LSTM的模型在GPU上训练，" + body, ""),
        ("采用 deep learning 方法，" + body, "采用deep learning方法，" + body, ""),
        ("本研究很重要。", None, "too_short"),
    ]
    for raw, want, reason in cases:
        got, why = clean_generated(raw, seed)
        assert why == reason and (want is None or got == want), (raw[:30], got and got[-30:], why)
    long_text, why = clean_generated(body * 20, seed)
    assert not why and len(long_text) <= MAX_CHARS and long_text.endswith("。"), why

    d = tempfile.mkdtemp()
    seeds = os.path.join(d, "seeds.jsonl")
    out = os.path.join(d, "gen.jsonl")
    with io.open(seeds, "w", encoding="utf-8") as f:
        for i in range(20):
            f.write(TextSample(text="数字媒介使用对城市青年社会资本的影响研究引言。" * 4, label=0,
                               scenario="academic_master", origin="thesis", doc_id=f"t-{i}",
                               meta={"title": f"标题{i}"}).to_json() + nl)
    args = argparse.Namespace(seeds=seeds, out=out, engine="stub", model=None, temps="0.7,1.0", n=100, resume=False,
                              workers=8)
    cnt = run(args)
    rows = [json.loads(x) for x in io.open(out, encoding="utf-8")]
    assert cnt["ok"] == len(rows) > 0 and sum(cnt.values()) == 20 * 2 * 3, cnt
    assert len({r["doc_id"] for r in rows}) == len(rows) and len({r["text"] for r in rows}) == len(rows)
    assert all(r["label"] == 1 and r["meta"]["model"] == "stub" and MIN_CHARS <= len(r["text"]) <= MAX_CHARS
               and nl not in r["text"] and not r["text"].startswith("好的") and r["text"].endswith("。")
               for r in rows)
    with io.open(out, "w", encoding="utf-8") as f:
        f.writelines(json.dumps(r, ensure_ascii=False) + nl for r in rows[: len(rows) // 2])
    args.resume = True
    run(args)
    again = [json.loads(x) for x in io.open(out, encoding="utf-8")]
    assert sorted(r["doc_id"] for r in again) == sorted(r["doc_id"] for r in rows), "续跑应正好补齐"
    print(f"generate selftest ok：清洗规则 {len(cases) + 1} 例命中；8 线程并发 {dict(cnt)}，无重复无套话、单段完整句，续跑补齐")


def main() -> None:
    ap = argparse.ArgumentParser(description="论文域 AI 文本生成（L2）")
    ap.add_argument("--seeds", help="种子 JSONL（label=0 的人类样本）")
    ap.add_argument("--out", help="输出 JSONL（append 续跑）")
    ap.add_argument("--engine", choices=["llm", "stub"], default="llm")
    ap.add_argument("--model", help="覆盖 PARAPHRASE_MODEL，如 qwen-plus / deepseek-chat")
    ap.add_argument("--temps", default="0.7,1.0", help="逗号分隔温度")
    ap.add_argument("--n", type=int, default=2000, help="取前 N 个种子")
    ap.add_argument("--resume", action="store_true", help="跳过已产出的 doc_id")
    ap.add_argument("--workers", type=int, default=8, help="并发请求数；按 API 限流调，429 多就调小")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        _selftest()
    elif a.seeds and a.out:
        run(a)
    else:
        ap.error("需要 --seeds 和 --out，或 --selftest")


if __name__ == "__main__":
    main()
