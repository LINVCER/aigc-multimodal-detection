"""
论文段落大模型清洗（只删不改）
==============================

规则切段漏掉的残渣（粘进正文的页眉、表格行、脚注、半句）交给大模型标出来，由程序删除并校验。
大模型**不改写任何字**：它只返回「要删的原文片段」或「整段丢弃」，程序逐条在原文里定位删除，
再核对结果是原文的子序列、长度够、以句末标点结尾。任何一条不满足就保留原段、记入复核清单。

为什么只删不改：label 0 是作者原文，大模型一旦改写就成了「润色文本」，标签就错了。

评测集（split 不在 train/val）一律原样透传、不发给大模型；validate_dataset 会把带删改记录的评测段判为 error。

用法::

    # 需要先确认：论文原文发往外部 API 是否获准（数据合规），以及用哪家模型
    PARAPHRASE_BASE_URL=... PARAPHRASE_API_KEY=... PARAPHRASE_MODEL=qwen-plus \\
    python -m ml.datasets.text.llm_trim --in thesis.jsonl --out thesis.trim.jsonl --resume

    python -m ml.datasets.text.llm_trim --selftest

产出：``--out`` 为保留的段（处理过的都带 meta.llm_trim）；同名 ``.rejects.jsonl`` 为整段丢弃与校验不通过的段，供人工复核。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
from collections import Counter

from ml.datasets.text.ingest_thesis import SENT_END_RE
from ml.datasets.text.llm_pool import CircuitOpen, bounded_map
from ml.datasets.text.schema import MIN_CHARS, content_hash
from ml.datasets.text.validate_dataset import TRAIN_SPLITS

log = logging.getLogger("llm_trim")

PROMPT = """你是学位论文语料清洗员。下面是从 PDF 抽出的一段论文正文，可能混入了不属于正文的残渣：
页眉页脚、页码、表格里的数字行、脚注或参考文献条目、图表标题、目录行、半截句子。

只允许删除，不允许改写、补全、调换任何字。按 JSON 回答，不要输出其它内容：
{{"verdict": "keep|trim|drop", "delete": ["要删除的原文片段，逐字照抄"], "reason": "一句话"}}

- keep：全是正文，delete 为空
- trim：删掉 delete 里的片段后剩下的是完整正文
- drop：整段不是正文或残缺到无法使用

段落：
{text}"""

JSON_OBJ = re.compile(r"\{.*\}", re.S)


def parse_reply(reply: str) -> dict:
    """从模型回复里取 JSON（容忍代码块包裹）；取不到抛 ValueError。"""
    m = JSON_OBJ.search(reply or "")
    if not m:
        raise ValueError("回复里没有 JSON")
    d = json.loads(m.group(0))
    if d.get("verdict") not in ("keep", "trim", "drop"):
        raise ValueError(f"verdict 非法：{d.get('verdict')}")
    if not isinstance(d.get("delete", []), list) or not all(isinstance(x, str) for x in d.get("delete", [])):
        raise ValueError("delete 不是字符串列表")
    return d


def is_subsequence(short: str, long: str) -> bool:
    """short 能否由 long 只删字符得到。"""
    it = iter(long)
    return all(ch in it for ch in short)


def apply_deletions(text: str, fragments: list[str], max_ratio: float) -> tuple[str | None, str]:
    """
    按片段逐条删除并校验，返回 (新文本, 问题)；新文本为 None 表示不接受。
    片段必须在当前文本里恰好出现一次，避免删错位置。
    """
    out = text
    for frag in fragments:
        if not frag.strip():
            continue
        n = out.count(frag)
        if n != 1:
            return None, f"片段出现 {n} 次：{frag[:30]}"
        out = out.replace(frag, "", 1)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    if not is_subsequence(out, text):
        return None, "结果不是原文的子序列"
    if 1 - len(out) / max(len(text), 1) > max_ratio:
        return None, f"删除超过 {max_ratio:.0%}"
    if len(out) < MIN_CHARS:
        return None, "删后过短"
    if not SENT_END_RE.search(out):
        return None, "删后不以句末标点结尾"
    return out, ""


def trim_row(row: dict, reply: str, model: str, max_ratio: float) -> tuple[dict | None, dict | None]:
    """按模型回复处理一行，返回 (保留行, 复核行)，二者恰有一个非 None。"""
    text = row["text"]
    meta = row.setdefault("meta", {})
    rec = {"model": model, "src_hash": content_hash(text)}
    try:
        d = parse_reply(reply)
    except Exception as e:   # 回复不合格：原样保留，记 invalid
        meta["llm_trim"] = {**rec, "verdict": "invalid", "reason": str(e)[:200]}
        return row, None
    rec.update(verdict=d["verdict"], reason=str(d.get("reason", ""))[:200])
    if d["verdict"] == "drop":
        meta["llm_trim"] = rec
        return None, row
    if d["verdict"] == "keep" or not d.get("delete"):
        meta["llm_trim"] = {**rec, "verdict": "keep"}
        return row, None
    new, problem = apply_deletions(text, d["delete"], max_ratio)
    if new is None:
        meta["llm_trim"] = {**rec, "verdict": "rejected", "reason": problem, "proposed": d["delete"]}
        return None, row
    row["text"] = new
    meta["llm_trim"] = {**rec, "deleted": d["delete"]}
    return row, None


def run(inp: str, out: str, engine, max_ratio: float, resume: bool, workers: int = 8) -> Counter:
    """
    并发处理 inp → out / rejects：工作线程只调接口（llm_pool.bounded_map），解析、校验、写文件都在主线程。
    接口报错的段不写出，--resume 时会重试；接口持续失败会熔断。
    @param inp 输入 JSONL
    @param out 输出 JSONL，复核清单写在同名 .rejects.jsonl
    @param engine 有 generate(prompt) 的客户端
    @param max_ratio 单段删除占比上限
    @param resume 是否追加并跳过已处理段
    @param workers 并发数
    @return 各结论计数
    """
    rejects = os.path.splitext(out)[0] + ".rejects.jsonl"
    done: set[str] = set()
    if resume:
        for path in (out, rejects):
            if os.path.exists(path):
                for line in open(path, encoding="utf-8"):
                    r = json.loads(line)
                    h = (r.get("meta") or {}).get("llm_trim", {}).get("src_hash")
                    done.add(h or content_hash(r["text"]))
    mode = "a" if resume else "w"
    model = getattr(engine, "model", "stub")
    cnt: Counter = Counter()
    with open(out, mode, encoding="utf-8") as fo, open(rejects, mode, encoding="utf-8") as fr:

        def todo():
            # 由 bounded_map 在主线程惰性消费：已处理的跳过，评测集原样写出，只有训练段送去调接口
            for line in open(inp, encoding="utf-8"):
                row = json.loads(line)
                if content_hash(row["text"]) in done:
                    cnt["resumed"] += 1
                elif row.get("split", "") not in TRAIN_SPLITS:
                    fo.write(json.dumps(row, ensure_ascii=False) + "\n")
                    cnt["eval_passthrough"] += 1
                else:
                    yield row

        try:
            for row, reply, exc in bounded_map(lambda r: engine.generate(PROMPT.format(text=r["text"])), todo(), workers):
                if exc is not None:
                    cnt["api_error"] += 1
                    log.warning("调用失败（--resume 重试）：%s", exc)
                    continue
                kept, rej = trim_row(row, reply, model, max_ratio)
                target = kept or rej
                (fo if kept else fr).write(json.dumps(target, ensure_ascii=False) + "\n")
                cnt[target["meta"]["llm_trim"]["verdict"]] += 1
        except CircuitOpen as e:
            log.error("%s", e)
            cnt["circuit_open"] = 1
    return cnt


class ScriptedEngine:
    """自测用：按段首字匹配返回预设回复。"""

    model = "stub"

    def __init__(self, replies: dict[str, str]):
        self.replies = replies
        self.down = True   # 回复为 RAISE 的段模拟接口故障，down=False 后恢复

    def generate(self, prompt: str) -> str:
        para = prompt.rsplit("段落：\n", 1)[1]
        for k, v in self.replies.items():
            if para.startswith(k):
                if v == "RAISE":
                    if self.down:
                        raise ConnectionError("模拟接口故障")
                    break
                return v
        return '{"verdict": "keep", "delete": [], "reason": ""}'


def _selftest() -> None:
    """离线自测：合法删除生效；改写、片段不唯一、删过头、删出半句、回复不合格都被拒或原样保留；评测集不送模型。"""
    import tempfile

    body = "本研究围绕城市交通流量预测问题展开系统分析，结合历史观测数据与多源外部因素构建预测模型，并在多个真实路网上验证了方法的有效性。"
    header = "重庆大学硕士学位论文"
    tail = "后续工作还包括更多路网的扩展实验验证。"
    trim = lambda *frags: {"verdict": "trim", "delete": list(frags)}
    # 段首字母 → (原文, 模型回复, 期望 verdict, 期望原因片段)
    cases = {
        "A": ("A" + body + header + body, trim(header), "trim", ""),
        "B": ("B" + body + body + tail, trim("验证。"), "rejected", "句末"),
        "C": ("C" + body + body, trim("城市交通流量的预测"), "rejected", "出现 0 次"),   # 想改写，片段对不上原文
        "D": ("D" + body + body, trim(body), "rejected", "出现 2 次"),
        "E": ("E" + body + body, trim("E" + body), "rejected", "删除超过"),
        "F": ("F表1-1 各园游戏时间统计 1 实验幼儿园 120 135", {"verdict": "drop"}, "drop", ""),
        "G": ("G" + body + body, "抱歉，我无法处理", "invalid", "JSON"),
        "H": ("H" + body + body, {"verdict": "keep", "delete": []}, "keep", ""),
    }
    n_bulk = 200   # 批量 keep 段，跑出真实并发
    replies = {k: v[1] if isinstance(v[1], str) else json.dumps(v[1], ensure_ascii=False) for k, v in cases.items()}
    with tempfile.TemporaryDirectory() as d:
        inp, out = os.path.join(d, "in.jsonl"), os.path.join(d, "out.jsonl")
        rows = [{"text": v[0], "label": 0, "split": "", "meta": {}} for v in cases.values()]
        rows.append({"text": "Z" + body + header, "label": 0, "split": "eval_real_thesis", "meta": {}})
        rows.append({"text": "J" + body + body, "label": 0, "split": "", "meta": {}})   # 首次调用接口故障
        replies["J"] = "RAISE"
        rows += [{"text": f"K{i}" + body + body, "label": 0, "split": "", "meta": {}} for i in range(n_bulk)]
        with open(inp, "w", encoding="utf-8") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
        engine = ScriptedEngine(replies)
        cnt = run(inp, out, engine, 0.4, resume=False, workers=8)
        assert cnt["api_error"] == 1 and cnt["keep"] == n_bulk + 1, cnt
        lines = [json.loads(x) for x in open(out, encoding="utf-8")]
        assert len({x["text"] for x in lines}) == len(lines), "并发写出了重复行"
        kept = {r["text"][0]: r for r in lines}
        rej = {r["text"][0]: r for r in map(json.loads, open(os.path.splitext(out)[0] + ".rejects.jsonl", encoding="utf-8"))}
        for k, (text, _, verdict, reason) in cases.items():
            r = kept.get(k) or rej.get(k)
            rec = r["meta"]["llm_trim"]
            assert rec["verdict"] == verdict and reason in rec.get("reason", ""), (k, rec)
            assert is_subsequence(r["text"], text), k
        assert kept["A"]["text"] == "A" + body + body and kept["A"]["meta"]["llm_trim"]["deleted"] == [header]
        assert set(rej) == {"B", "C", "D", "E", "F"} and kept["G"]["text"] == cases["G"][0] and "J" not in kept
        assert kept["Z"] == rows[len(cases)]   # 评测集原样透传
        engine.down = False   # 接口恢复后续跑：只重试故障那段
        cnt2 = run(inp, out, engine, 0.4, resume=True)
        assert cnt2["resumed"] == len(rows) - 1 and cnt2["keep"] == 1, cnt2
    print(f"llm_trim selftest ok：{dict(cnt)}；改写 / 片段不唯一 / 删过头 / 删出半句均被拒，评测集原样透传，接口故障段续跑重试，8 线程 {n_bulk} 段无重复")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--in", dest="inp")
    p.add_argument("--out")
    p.add_argument("--model", help="覆盖 PARAPHRASE_MODEL")
    p.add_argument("--max-delete-ratio", type=float, default=0.4, help="单段删除字数占比上限，超过视为不可信")
    p.add_argument("--resume", action="store_true", help="追加写，跳过 out / rejects 里已处理的段")
    p.add_argument("--workers", type=int, default=8, help="并发请求数；按 API 限流调")
    p.add_argument("--selftest", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.selftest:
        _selftest()
        return
    if not (args.inp and args.out):
        p.error("需要 --in 与 --out")
    from ml.datasets.text.generate_thesis_domain import GenEngine
    engine = GenEngine(model=args.model, temperature=0.0)
    cnt = run(args.inp, args.out, engine, args.max_delete_ratio, args.resume, args.workers)
    print("完成：", dict(cnt), f"；复核清单 {os.path.splitext(args.out)[0]}.rejects.jsonl")


if __name__ == "__main__":
    main()
