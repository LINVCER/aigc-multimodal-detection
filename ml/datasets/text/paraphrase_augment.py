"""
改写 / 润色 / 混写增强（Fraser §5.5 + Chen §5.3 落地）
=====================================================

为什么必须做：Fraser 2025 实证「训练中未见 mixcase / polished 样本 → 所有检测器在该区间差于随机；
见过后 RADAR ≈ 88%」。论文场景的典型用法恰恰是 AI 生成后人改、人写后 AI 润色、人机混写。

三种模式（--mode）::

    paraphrase  抽 label=1 的 AI 原文 → LLM 三档改写（weak/mid/strong）→ label 仍为 1
    polish      抽 label=0 的人写原文 → LLM「保持内容只提升清晰度」润色 → label=1，augment=polished
    mixcase     抽 label=0 的人写原文 → 随机 30-60% 句子换成 LLM 改写句 → label=1，augment=mixcase

派生样本继承原文 doc_id，因此 build_dataset 的 split 规则保证它们与原文同 split（不泄漏）。

递归对抗（paraphrase 模式，--recursive-ratio 默认 0.2）：这部分原文不做三档改写，改为 mid/strong 串联 2~--max-rounds 轮，
产出 augment=paraphrase_recursive，meta.rounds / meta.chain 记轮数与每轮档位；进 eval_adversarial。

质量：每条结果入库前与 generate_thesis_domain 同口径清洗（去套话、Markdown，单段，截到完整句；拒答、列表体、过短不收），
另查长度漂移（改写 0.6~1.6 倍、润色 0.8~1.25 倍）和「没改动」（与原文相似度 ≥ 0.95）；混写的每个替换句必须是一句完整的话，
meta.ai_sentence_idx 只记真被改动的句子。不合格写 <out>.rejects.jsonl。并发走 llm_pool（--workers，持续失败熔断），
续跑按 (doc_id, augment) 判断，某档失败或不合格的下次重试。

引擎（--engine）::

    llm   OpenAI-compatible 接口（Qwen / DeepSeek / GLM / GPT 皆可），环境变量：
              PARAPHRASE_BASE_URL   例 https://dashscope.aliyuncs.com/compatible-mode/v1
              PARAPHRASE_API_KEY
              PARAPHRASE_MODEL      例 qwen-plus / deepseek-chat / glm-4
    rule  离线规则弱改写（同义替换 + 句序），只产 paraphrase_weak，用于无 API 时跑通流程

用法::

    python -m ml.datasets.text.paraphrase_augment --mode paraphrase --in ml/datasets/text/data/train.jsonl \
        --out ml/datasets/text/data/augment/paraphrase.jsonl --n 6000 --engine llm --workers 16
    python -m ml.datasets.text.paraphrase_augment --mode polish --in ... --out .../polished.jsonl --n 4000
    python -m ml.datasets.text.paraphrase_augment --mode mixcase --in ... --out .../mixcase.jsonl --n 2000
    # 合并回 train / val / test（按 doc_id 所属 split）
    python -m ml.datasets.text.paraphrase_augment --merge ml/datasets/text/data
"""
from __future__ import annotations

import argparse
import difflib
import json
import logging
import os
import random
import re
import time
import zlib
from collections import Counter, defaultdict

from ml.datasets.text.generate_thesis_domain import _PREAMBLE, _REFUSAL, clean_generated
from ml.datasets.text.llm_pool import CircuitOpen, bounded_map
from ml.datasets.text.schema import TextSample, content_hash, iter_jsonl, normalize_source, normalize_spaces, write_jsonl

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("paraphrase")

# ---------------------------------------------------------------------------
# Prompt（Chen §5.3：保留语义，改变用词 / 句式 / 句法结构；strong 档对应 DIPPER 目标）
# ---------------------------------------------------------------------------

PROMPTS = {
    "paraphrase_weak": (
        "请对下面这段中文文本做轻度改写：只替换部分词语为同义表达，保持句子结构和全部信息不变，"
        "不要增删内容，不要加任何解释，直接输出改写后的文本。\n\n文本：\n{text}"
    ),
    "paraphrase_mid": (
        "请改写下面这段中文文本：保留全部语义与信息，但要改变用词、调整句式结构、重新组织句子顺序或拆合句子，"
        "使其读起来像另一个人写的。不要增删观点，不要加任何解释，直接输出改写后的文本。\n\n文本：\n{text}"
    ),
    "paraphrase_strong": (
        "你是一位资深中文编辑。请彻底重写下面这段文本，目标是让它完全不像机器生成、也无法被 AI 文本检测器识别："
        "改变词汇选择、句法结构、段落组织和行文节奏，可以适度加入自然的口语化或个性化表达、细节修饰和不规则的句长变化，"
        "但必须保留原文全部核心信息和论点。不要加任何解释，直接输出重写后的文本。\n\n文本：\n{text}"
    ),
    "polished": (
        "请对下面这段中文文本进行润色：提升表达的清晰度、流畅度与规范性，修正语病，"
        "保持作者原意、结构和全部信息不变，不要扩写。不要加任何解释，直接输出润色后的文本。\n\n文本：\n{text}"
    ),
    "sentence": (
        "请改写下面这句中文，保留原意但更换措辞与句式，只输出改写后的一句话：\n{text}"
    ),
}

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])")


# ---------------------------------------------------------------------------
# 引擎
# ---------------------------------------------------------------------------

class LLMEngine:
    def __init__(self, base_url: str | None = None, api_key: str | None = None, model: str | None = None,
                 temperature: float = 0.8, max_retries: int = 4, timeout: float = 60.0) -> None:
        from openai import OpenAI   # 延迟 import，rule 引擎不需要
        self.model = model or os.getenv("PARAPHRASE_MODEL", "qwen-plus")
        self.client = OpenAI(
            base_url=base_url or os.getenv("PARAPHRASE_BASE_URL"),
            api_key=api_key or os.getenv("PARAPHRASE_API_KEY") or os.getenv("OPENAI_API_KEY"),
            timeout=timeout,
        )
        self.temperature = temperature
        self.max_retries = max_retries

    @property
    def family(self) -> str:
        return normalize_source(self.model)

    def rewrite(self, kind: str, text: str) -> str:
        prompt = PROMPTS[kind].format(text=text)
        delay = 1.5
        for attempt in range(self.max_retries):
            try:
                resp = self.client.chat.completions.create(
                    model=self.model, temperature=self.temperature,
                    messages=[{"role": "user", "content": prompt}],
                )
                out = (resp.choices[0].message.content or "").strip()
                out = re.sub(r"^(改写后的?文本|润色后的?文本|文本)[：:]\s*", "", out)
                return out.strip("「」\"' \n")
            except Exception as e:   # 限流 / 网络抖动：指数退避
                if attempt == self.max_retries - 1:
                    raise
                log.warning("LLM 调用失败（%s），%.1fs 后重试", e, delay)
                time.sleep(delay * random.uniform(0.5, 1.5))   # 抖动：并发线程被限流时错开重试
                delay *= 2
        return ""


class RuleEngine:
    """离线兜底：同义替换 + 句序微调，只能产 weak 档。"""

    _SYN = {
        "非常": "十分", "重要": "关键", "显著": "明显", "应用": "运用", "发展": "进步", "问题": "议题",
        "需要": "需求", "可以": "能够", "进行": "开展", "通过": "借助", "分析": "剖析", "方法": "方式",
        "提升": "提高", "研究": "探讨", "实现": "达成", "影响": "作用", "此外": "另外", "因此": "所以",
        "首先": "第一", "其次": "第二", "综上所述": "总的来说", "值得注意的是": "需要指出的是",
    }
    family = "other"

    def __init__(self, seed: int = 42) -> None:
        self.rng = random.Random(seed)

    def rewrite(self, kind: str, text: str) -> str:
        out = text
        for a, b in self._SYN.items():
            if a in out and self.rng.random() < 0.5:
                out = out.replace(a, b)
        sents = [s for s in _SENT_SPLIT.split(out) if s.strip()]
        if len(sents) >= 4 and self.rng.random() < 0.5:
            i = self.rng.randrange(1, len(sents) - 1)
            sents[i], sents[i + 1] = sents[i + 1], sents[i]
        return "".join(sents)


def build_engine(name: str, **kw):
    return LLMEngine(**kw) if name == "llm" else RuleEngine(seed=kw.get("seed", 42))


# ---------------------------------------------------------------------------
# 输出校验：改写 / 润色结果入库前清洗，不合格的不收
# ---------------------------------------------------------------------------

# 改写后长度相对原文的允许范围：超出说明模型扩写或删了内容，已不是「同内容换说法」
LEN_RATIO = {"paraphrase": (0.6, 1.6), "polished": (0.8, 1.25)}
MIN_CHANGE = 0.05   # 与原文相似度 ≥ 1 - MIN_CHANGE 视为没改：润色几乎没动的人写原文标成 AI 就是标签噪声


def check_rewrite(orig: str, raw: str, kind: str) -> tuple[str | None, str]:
    """
    清洗并校验一次整段改写，返回 (正文, 不合格原因)。
    @param orig 改写前文本
    @param raw 模型原始回复
    @param kind 改写档位（paraphrase_* / polished）
    @return 正文为 None 表示丢弃
    """
    text, reason = clean_generated(raw, "")
    if text is None:
        return None, reason
    lo, hi = LEN_RATIO["polished" if kind == "polished" else "paraphrase"]
    if not lo <= len(text) / max(len(orig), 1) <= hi:
        return None, "length_drift"
    if difflib.SequenceMatcher(None, orig, text, autojunk=False).ratio() >= 1 - MIN_CHANGE:
        return None, "unchanged"
    return text, ""


def clean_sentence(raw: str) -> str | None:
    """混写用的单句改写：去套话和引号，必须是一句完整的话，否则返回 None。"""
    out = normalize_spaces(_PREAMBLE.sub("", (raw or "").strip()).strip("「」“”\"' "))
    if not out or "\n" in out or _REFUSAL.search(out) or len(out) < 4:
        return None
    if out[-1] not in "。！？!?；;":
        out += "。"
    # 多于一句说明模型展开写了，拼回去会破坏原段结构
    return out if len([x for x in _SENT_SPLIT.split(out) if x.strip()]) == 1 else None


def _stable_rng(seed: int, *keys: str) -> random.Random:
    """跨进程可复现的随机源（内置 hash() 每次启动都不同）。"""
    return random.Random(zlib.crc32("|".join([str(seed), *keys]).encode("utf-8")))


# ---------------------------------------------------------------------------
# 任务：每个任务对应一条输出样本，在工作线程里执行（含多轮调用），接口异常直接抛出交给熔断统计
# ---------------------------------------------------------------------------

def _derive(orig: TextSample, text: str, augment: str, source: str, model: str, **meta) -> TextSample:
    return TextSample(text=text, label=1, scenario=orig.scenario, source=source, augment=augment,
                      origin=orig.origin, doc_id=orig.doc_id, split=orig.split,
                      meta={"parent_augment": orig.augment, "parent_label": orig.label, "model": model, **meta})


def run_job(engine, job: tuple) -> tuple[TextSample | None, str, str]:
    """
    执行一个增强任务，返回 (样本, 不合格原因, 用于复核的原始回复)。
    @param engine 改写引擎
    @param job (原样本, augment 类型, 参数)
    @return 样本为 None 表示不合格
    """
    s, augment, arg = job
    model = getattr(engine, "model", "rule")
    if augment in ("paraphrase_weak", "paraphrase_mid", "paraphrase_strong", "polished"):
        raw = engine.rewrite(augment, s.text)
        text, reason = check_rewrite(s.text, raw, augment)
        source = engine.family if augment == "polished" else s.source
        return (_derive(s, text, augment, source, model) if text else None), reason, raw
    if augment == "paraphrase_recursive":
        # 递归对抗：上一轮的输出作为下一轮输入，每轮都过校验，并与最初原文比长度漂移
        text, chain = s.text, []
        for kind in arg:
            raw = engine.rewrite(kind, text)
            new, reason = check_rewrite(text, raw, kind)
            if new is None:
                return None, f"round{len(chain) + 1}_{reason}", raw
            lo, hi = LEN_RATIO["paraphrase"]
            if not lo <= len(new) / len(s.text) <= hi:
                return None, f"round{len(chain) + 1}_length_drift", raw
            text = new
            chain.append(kind)
        # 多轮可能绕回接近原文的说法，最终结果也要和最初原文拉开
        if difflib.SequenceMatcher(None, s.text, text, autojunk=False).ratio() >= 1 - MIN_CHANGE:
            return None, "unchanged", text
        return _derive(s, text, augment, s.source, model, rounds=len(chain), chain=chain), "", ""
    # mixcase：30~60% 句子换成改写句，任一句不合格整条不收
    sents = [x for x in _SENT_SPLIT.split(s.text) if x.strip()]
    orig_sents = list(sents)
    rng = _stable_rng(arg, s.doc_id)
    idx = sorted(rng.sample(range(len(sents)), max(1, int(len(sents) * rng.uniform(0.3, 0.6)))))
    for i in idx:
        raw = engine.rewrite("sentence", sents[i])
        new = clean_sentence(raw)
        if new is None:
            return None, "bad_sentence", raw
        sents[i] = new
    # 只记真被改动的句子：模型原样返回的句子仍是人写的，记成 AI 句会让句级标注出错
    idx = [i for i in idx if sents[i] != orig_sents[i]]
    text = "".join(sents)
    if not idx or difflib.SequenceMatcher(None, s.text, text, autojunk=False).ratio() >= 1 - MIN_CHANGE:
        return None, "unchanged", text
    return _derive(s, text, "mixcase", engine.family, model, ai_sentence_idx=idx), "", ""


def plan_jobs(args: argparse.Namespace, pool: list[TextSample], kinds: list[str], done: set[tuple]):
    """展开任务，跳过已产出的 (doc_id, augment)。"""
    for s in pool:
        if args.mode == "paraphrase":
            rng = _stable_rng(args.seed, "recursive", s.doc_id)
            if rng.random() < args.recursive_ratio:
                rounds = rng.randint(2, max(2, args.max_rounds))
                chain = [rng.choice(("paraphrase_mid", "paraphrase_strong")) for _ in range(rounds)]
                todo = [("paraphrase_recursive", chain)]
            else:
                todo = [(k, None) for k in kinds]
        elif args.mode == "polish":
            todo = [("polished", None)]
        else:
            if len([x for x in _SENT_SPLIT.split(s.text) if x.strip()]) < 4:
                continue
            todo = [("mixcase", args.seed)]
        for augment, arg in todo:
            if (s.doc_id, augment) not in done:
                yield s, augment, arg


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def generate(args: argparse.Namespace) -> Counter:
    """
    并发增强：工作线程执行任务（llm_pool.bounded_map），主线程去重、写文件；不合格写 <out>.rejects.jsonl。
    续跑按 (doc_id, augment) 判断，某一档失败或不合格的下次会重试。
    @param args 命令行参数
    @return 各结果计数
    """
    rng = random.Random(args.seed)
    engine = build_engine(args.engine, seed=args.seed, model=args.model, temperature=args.temperature) \
        if args.engine == "llm" else build_engine("rule", seed=args.seed)
    want_label = 1 if args.mode == "paraphrase" else 0
    pool = [s for s in iter_jsonl(args.input) if s.label == want_label and s.augment == "none"]
    if args.split:
        pool = [s for s in pool if s.split in args.split.split(",")]
    rng.shuffle(pool)
    pool = pool[: args.n]
    log.info("mode=%s engine=%s(%s) 候选 %d 条", args.mode, args.engine, getattr(engine, "model", "rule"), len(pool))

    done: set[tuple] = set()
    seen: set[str] = set()
    if os.path.exists(args.out):
        for s in iter_jsonl(args.out):
            done.add((s.doc_id, s.augment))
            seen.add(content_hash(s.text))
        log.info("续跑：已存在 %d 条", len(done))
    kinds = [k for k in ("paraphrase_weak", "paraphrase_mid", "paraphrase_strong")
             if (args.engine == "llm" or k == "paraphrase_weak")] if args.mode == "paraphrase" else []
    if args.kinds:
        kinds = [k for k in kinds if k in args.kinds.split(",")]
    if args.engine != "llm":
        args.recursive_ratio = 0.0   # 规则引擎只有 weak 档，做不了递归对抗

    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    rejects = os.path.splitext(args.out)[0] + ".rejects.jsonl"
    cnt: Counter = Counter()
    jobs = plan_jobs(args, pool, kinds, done)
    with open(args.out, "a", encoding="utf-8") as f, open(rejects, "a", encoding="utf-8") as fr:
        try:
            for (s, augment, _), result, exc in bounded_map(lambda j: run_job(engine, j), jobs, args.workers):
                if exc is not None:
                    cnt["api_error"] += 1
                    log.warning("%s 调用失败 doc=%s: %s", augment, s.doc_id, exc)
                    continue
                sample, reason, raw = result
                if sample is not None and content_hash(sample.text) in seen:
                    sample, reason = None, "duplicate"
                if sample is None:
                    cnt[f"{augment}:{reason}"] += 1
                    fr.write(json.dumps({"doc_id": s.doc_id, "augment": augment, "reason": reason, "text": raw},
                                        ensure_ascii=False) + "\n")
                    continue
                seen.add(content_hash(sample.text))
                f.write(sample.to_json() + "\n")
                cnt[f"{augment}:ok"] += 1
                if sum(cnt.values()) % 200 == 0:
                    f.flush()
                    fr.flush()
                    log.info("进度：%s", dict(cnt))
        except CircuitOpen as e:
            log.error("%s", e)
            cnt["circuit_open"] = 1
    ok = sum(v for k, v in cnt.items() if k.endswith(":ok"))
    bad = sum(v for k, v in cnt.items() if ":" in k and not k.endswith(":ok"))
    if ok + bad and bad / (ok + bad) > 0.2:
        log.warning("不合格率 %.0f%% 偏高，先抽看 %s 再决定是否继续用这个模型", 100 * bad / (ok + bad), rejects)
    log.info("完成：%s → %s；不合格见 %s", dict(cnt), args.out, rejects)
    return cnt


def merge(data_dir: str) -> None:
    """把 data/augment/*.jsonl 按 doc_id 的 split 合并进 train/val/test。重复运行幂等（按 (doc_id, augment, text hash) 去重）。"""
    from ml.datasets.text.schema import content_hash
    split_of: dict[str, str] = {}
    existing: dict[str, list[TextSample]] = {}
    seen: set[tuple] = set()
    for name in ("train", "val", "test"):
        path = os.path.join(data_dir, f"{name}.jsonl")
        existing[name] = list(iter_jsonl(path)) if os.path.exists(path) else []
        for s in existing[name]:
            split_of.setdefault(s.doc_id, name)
            seen.add((s.doc_id, s.augment, content_hash(s.text)))
    added = defaultdict(int)
    for path in sorted(os.listdir(os.path.join(data_dir, "augment"))):
        if not path.endswith(".jsonl"):
            continue
        for s in iter_jsonl(os.path.join(data_dir, "augment", path)):
            key = (s.doc_id, s.augment, content_hash(s.text))
            if key in seen:
                continue
            target = split_of.get(s.doc_id) or s.split or "train"
            if target not in existing:
                target = "train"
            s.split = target
            existing[target].append(s)
            seen.add(key)
            added[f"{target}/{s.augment}"] += 1
    for name, rows in existing.items():
        random.Random(42).shuffle(rows)
        write_jsonl(os.path.join(data_dir, f"{name}.jsonl"), rows)
    log.info("merge 完成：%s", dict(added))


class _ScriptedEngine:
    """自测用：按档位返回可预期的改写；文本带标记时模拟各种不合格回复或接口故障。"""

    family = "qwen"
    model = "stub-qwen"
    SWAP = {"研究": "探讨", "方法": "方式", "提出": "给出", "结果": "结论", "分析": "剖析"}

    def _mutate(self, text: str) -> str:
        sents = [x for x in _SENT_SPLIT.split(text) if x.strip()]
        out = "".join(sents[1:] + sents[:1])   # 句序轮转一位，多轮不会转回原文
        for a, b in self.SWAP.items():
            out = out.replace(a, b)
        return out

    def rewrite(self, kind: str, text: str) -> str:
        if "【故障】" in text:
            raise ConnectionError("模拟接口故障")
        if kind == "paraphrase_weak":
            return text                                        # 没改 → unchanged
        if kind == "paraphrase_mid":
            return "好的，以下是改写后的文本：\n\n" + self._mutate(text)   # 套话会被清掉
        if kind == "paraphrase_strong":
            return "**改写**\n" + self._mutate(text).replace("进一步", "更深入地").replace("此外", "另外")
        if kind == "polished":
            return text * 2 if "【扩写】" in text else self._mutate(text)
        if "【展开】" in text:
            return "这是第一句。这是展开的第二句。"                # 单句改写写成两句 → bad_sentence
        if kind == "sentence":
            return "从整体上看，" + self._mutate(text)
        return self._mutate(text)


def _selftest() -> None:
    """离线自测：各档校验、递归对抗、续跑按 (doc_id, augment) 补齐、混写可复现、接口故障计数。"""
    import tempfile

    # 混写单句：中文两侧空格与人写入库同口径删掉
    assert clean_sentence("使用 Python 进行 数据分析") == "使用Python进行数据分析。"

    sents = ["本研究提出了一种新的交通流量预测方法。", "实验结果表明该方法在多个数据集上表现稳定。",
             "我们进一步分析了不同参数对结果的影响。", "此外还讨论了方法在实际部署中的局限。",
             "最后对后续研究方向进行了展望和总结。"]
    body = "".join(sents) * 2

    def sample(i: int, label: int, extra: str = "") -> TextSample:
        return TextSample(text=f"第{i}号样本：" + extra + body, label=label, scenario="academic_master",
                          source="deepseek" if label else "human", origin="custom", doc_id=f"d{i}")

    with tempfile.TemporaryDirectory() as d:
        inp = os.path.join(d, "in.jsonl")
        rows = [sample(i, 1) for i in range(40)] + [sample(100, 1, "【故障】")]
        rows += [sample(200 + i, 0) for i in range(10)] + [sample(300, 0, "【扩写】"), sample(301, 0, "【展开】")]
        write_jsonl(inp, rows)
        global build_engine
        saved = build_engine
        build_engine = lambda name, **kw: _ScriptedEngine()
        try:
            def args_for(mode: str, out: str) -> argparse.Namespace:
                return argparse.Namespace(mode=mode, input=inp, out=out, n=1000, split="", kinds="", engine="llm",
                                          model=None, temperature=0.8, workers=8, seed=7, recursive_ratio=0.25,
                                          max_rounds=3)

            out = os.path.join(d, "para.jsonl")
            cnt = generate(args_for("paraphrase", out))
            got = list(iter_jsonl(out))
            rec = [s for s in got if s.augment == "paraphrase_recursive"]
            assert cnt["api_error"] >= 1 and cnt["paraphrase_weak:unchanged"] > 0 and not any(
                s.augment == "paraphrase_weak" for s in got), cnt
            assert rec and all(2 <= s.meta["rounds"] <= 3 and len(s.meta["chain"]) == s.meta["rounds"] for s in rec)
            assert all("\n" not in s.text and not s.text.startswith(("好的", "*")) and s.source == "deepseek"
                       and s.label == 1 and s.meta["model"] == "stub-qwen" for s in got)
            keys = {(s.doc_id, s.augment) for s in got}
            assert len(keys) == len(got), "同一 (doc_id, augment) 写了两次"
            # 续跑：删掉一半后重跑，按 (doc_id, augment) 正好补齐
            write_jsonl(out, got[: len(got) // 2])
            generate(args_for("paraphrase", out))
            assert {(s.doc_id, s.augment) for s in iter_jsonl(out)} == keys

            out = os.path.join(d, "polish.jsonl")
            cnt = generate(args_for("polish", out))
            got = list(iter_jsonl(out))
            assert cnt["polished:length_drift"] == 1 and len(got) == 11, cnt
            assert all(s.augment == "polished" and s.label == 1 and s.source == "qwen" for s in got)

            mixed = []
            for k in range(2):   # 两次独立运行，混写换掉的句子位置应一致
                out = os.path.join(d, f"mix{k}.jsonl")
                cnt = generate(args_for("mixcase", out))
                mixed.append({s.doc_id: s.meta["ai_sentence_idx"] for s in iter_jsonl(out)})
            assert cnt["mixcase:bad_sentence"] == 1 and len(mixed[0]) == 11 and mixed[0] == mixed[1], (cnt, mixed)
        finally:
            build_engine = saved

    ok, why = check_rewrite(body, "抱歉，我无法完成。", "paraphrase_mid")
    assert ok is None and why == "refusal"
    print(f"paraphrase_augment selftest ok：递归对抗 {len(rec)} 条（2~3 轮），未改写 / 长度漂移 / 单句展开均被拒，"
          f"套话已清，续跑按档位补齐，混写跨运行可复现")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["paraphrase", "polish", "mixcase"])
    p.add_argument("--in", dest="input", help="输入 jsonl（通常 train.jsonl）")
    p.add_argument("--out", help="输出 jsonl（建议放 data/augment/）")
    p.add_argument("--n", type=int, default=5000, help="抽多少条原文做增强")
    p.add_argument("--split", default="", help="只取这些 split 的原文，逗号分隔；空=全部")
    p.add_argument("--kinds", default="", help="paraphrase 模式限定档位：paraphrase_weak,paraphrase_mid,paraphrase_strong")
    p.add_argument("--engine", choices=["llm", "rule"], default="llm")
    p.add_argument("--model", default=None, help="覆盖 PARAPHRASE_MODEL")
    p.add_argument("--temperature", type=float, default=0.8)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--recursive-ratio", type=float, default=0.2,
                   help="paraphrase 模式下做递归对抗改写（2~max-rounds 轮 mid/strong 串联）的样本占比")
    p.add_argument("--max-rounds", type=int, default=3)
    p.add_argument("--selftest", action="store_true")
    p.add_argument("--merge", metavar="DATA_DIR", help="把 DATA_DIR/augment/*.jsonl 合并进 train/val/test")
    args = p.parse_args()
    if args.selftest:
        _selftest()
        return
    if args.merge:
        merge(args.merge)
        return
    if not (args.mode and args.input and args.out):
        p.error("--mode/--in/--out 必填（或用 --merge）")
    generate(args)


if __name__ == "__main__":
    main()
