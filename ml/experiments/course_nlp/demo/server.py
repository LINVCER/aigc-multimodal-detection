"""
课程演示服务：在本机浏览器里交互式检测中文 AI 生成文本
====================================================

与产品完全分开：
- 不使用 deploy/inference-python 与产品前端，不读写产品的 .env，不登记 VERSIONS.md（DetectRL 研究用许可，不部署）；
- 只监听 127.0.0.1，不提供修改监听地址的参数，局域网内其他机器访问不到；
- 只依赖 Python 标准库 + 训练侧的 checkpoint 加载代码，概率口径与 eval.py 完全一致
  （logits[:, 1] → 温度缩放 → Platt → 与阈值比较）。

用法::

    python -m ml.experiments.course_nlp.demo.server \\
        --model c1=ml/checkpoints/text/course/c1-cls-plain-1ep/best.pth \\
        --model c3=ml/checkpoints/text/course/c3-fusion/best.pth \\
        --evalset-dir ml/datasets/text/data/detectrl/evalsets

然后浏览器打开 http://127.0.0.1:7860 。示例文本在运行时从本地评测集随机抽取，不写入仓库。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import threading
import time
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s | %(message)s")
log = logging.getLogger("course-demo")

HOST = "127.0.0.1"                      # 固定本机，不开放给局域网
INDEX_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
MAX_TEXT_CHARS = 5000                   # 单次请求的文本上限，防止误粘贴整本书卡住演示

# 示例分组：键 → (展示名, 评测集名, 标签或 None, augment 或 None)
SAMPLE_GROUPS: dict[str, tuple[str, str, int | None, str | None]] = {
    "normal_human": ("正常 · 人类", "normal", 0, None),
    "normal_ai": ("正常 · AI", "normal", 1, None),
    "attack_mixcase": ("攻击 · 混写", "attack", 1, "mixcase"),
    "attack_backtranslate": ("攻击 · 回译", "attack", 1, "backtranslate"),
    "attack_homoglyph": ("攻击 · 形近字", "attack", 1, "homoglyph"),
    "len64_human": ("短文本 64 字 · 人类", "len64", 0, None),
    "len64_ai": ("短文本 64 字 · AI", "len64", 1, None),
}


# ---------------------------------------------------------------------------
# 模型
# ---------------------------------------------------------------------------

@dataclass
class DemoModel:
    """演示用的单个模型：名称 + 已加载的检测器 + 判定阈值"""
    name: str
    path: str
    det: Any
    threshold: float
    threshold_key: str


def load_models(specs: list[str], device: str, threshold_key: str, base_model: str | None) -> list[DemoModel]:
    """
    按 名称=路径 加载多个课程 checkpoint
    @param specs 形如 c3=ml/checkpoints/text/course/c3-fusion/best.pth 的列表
    @param device cpu / cuda
    @param threshold_key 判定阈值键（default_0_5 为主结果口径，youden 为补充口径）
    @param base_model 骨干模型本地路径（可选，离线时用）
    @return 已加载的模型列表
    """
    from ml.common.checkpoint import load_detector_from_checkpoint

    models = []
    for spec in specs:
        if "=" not in spec:
            raise SystemExit(f"--model 需要 名称=路径 格式：{spec}")
        name, path = spec.split("=", 1)
        if not os.path.isfile(path):
            raise SystemExit(f"找不到 checkpoint：{path}")
        t0 = time.time()
        det = load_detector_from_checkpoint(path, device=device, base_model_override=base_model)
        if threshold_key not in det.thresholds:
            raise SystemExit(f"{path} 里没有阈值 {threshold_key}，可选 {sorted(det.thresholds)}")
        thr = float(det.thresholds[threshold_key])
        log.info("已加载 %s：arch=%s version=%s 阈值[%s]=%.3f 耗时 %.1fs", name, det.arch,
                 det.hparams.get("version"), threshold_key, thr, time.time() - t0)
        models.append(DemoModel(name, path, det, thr, threshold_key))
    return models


def model_info(m: DemoModel) -> dict:
    """
    模型的展示信息（结构开关、版本、校准参数、阈值来源、val 指标）
    @param m 演示模型
    @return 可 JSON 序列化的字典
    """
    hp, mt = m.det.hparams, m.det.metrics
    val = mt.get("val") if isinstance(mt.get("val"), dict) else mt   # checkpoint 里指标在 val 子字典下
    return {
        "name": m.name, "version": hp.get("version"), "arch": m.det.arch,
        "backbone": hp.get("backbone"), "max_length": m.det.max_length,
        "use_cnn": m.det.arch != "cls_only" and bool(hp.get("use_cnn", True)),
        "use_surface": m.det.uses_surface, "source_head": int(hp.get("num_sources", 0)) > 0,
        "threshold": m.threshold, "threshold_key": m.threshold_key,
        "threshold_source": f"checkpoint.thresholds.{m.threshold_key}",
        "thresholds": dict(m.det.thresholds),
        "calibration": {"applied": True, "temperature": m.det.temperature,
                        "platt_a": m.det.platt_a, "platt_b": m.det.platt_b,
                        "ece_before": val.get("ece_before"), "ece_after": val.get("ece_after")},
        "tag": mt.get("tag"), "best_step": mt.get("best_step"),
        "val_auroc": val.get("auroc"), "val_macro_f1": val.get("macro_f1"),
    }


class Predictor:
    """把多个模型的推理包成一个线程安全的调用（HTTP 服务是多线程的，推理串行执行）"""

    def __init__(self, models: list[DemoModel], device: str) -> None:
        """
        @param models 已加载的模型
        @param device 推理设备
        """
        self.models = models
        self.device = device
        self._lock = threading.Lock()

    def predict(self, text: str) -> dict:
        """
        对一段文本跑全部模型
        @param text 待检测文本
        @return {models: [...], tokens, truncated, facts, ms}
        """
        import numpy as np
        import torch

        from ml.common.surface_features import extract_surface_features, surface_facts
        from ml.training.text.calibration import CalibrationParams, apply_calibration

        t0 = time.time()
        out, n_tokens, max_len = [], 0, 512
        with self._lock, torch.no_grad():
            for m in self.models:
                det = m.det
                max_len = det.max_length
                full = det.tokenizer(text, truncation=False, return_tensors=None)["input_ids"]
                n_tokens = len(full)
                enc = det.tokenizer(text, max_length=max_len, truncation=True, return_tensors="pt")
                ids, mask = enc["input_ids"].to(self.device), enc["attention_mask"].to(self.device)
                surf = None
                if det.uses_surface:
                    feats = det.scaler.transform(extract_surface_features(text)[None])
                    surf = torch.as_tensor(feats, dtype=torch.float32, device=self.device)
                logits = det.model(ids, mask, surf)
                raw = float(logits[0, 1].float().cpu())          # 与 eval.py 同口径：取 logits[:, 1]
                prob = float(apply_calibration(np.asarray([raw]),
                                               CalibrationParams(det.temperature, det.platt_a, det.platt_b))[0])
                out.append({"name": m.name, "prob": prob, "raw_logit": raw,
                            "raw_prob": float(1.0 / (1.0 + np.exp(-raw))),   # 未校准 sigmoid(raw_logit)
                            "calibration": {"applied": True, "temperature": det.temperature,
                                            "platt_a": det.platt_a, "platt_b": det.platt_b},
                            "threshold": m.threshold, "threshold_key": m.threshold_key,
                            "threshold_source": f"checkpoint.thresholds.{m.threshold_key}",
                            "version": det.hparams.get("version"),
                            "is_ai": prob >= m.threshold})
        return {"models": out, "tokens": n_tokens, "max_length": max_len, "truncated": n_tokens > max_len,
                "facts": surface_facts(text), "ms": round((time.time() - t0) * 1000)}


# ---------------------------------------------------------------------------
# 示例文本
# ---------------------------------------------------------------------------

class SamplePool:
    """从本地评测集按分组随机抽示例；只在内存里，不落盘"""

    def __init__(self, evalset_dir: str | None, seed: int | None = None) -> None:
        """
        @param evalset_dir 评测集目录（eval_*.jsonl），为空时不提供示例
        @param seed 随机种子；None 表示每次启动不同
        """
        self.rng = random.Random(seed)
        self.groups: dict[str, list[dict]] = {k: [] for k in SAMPLE_GROUPS}
        if not evalset_dir:
            return
        for key, (_, set_name, label, augment) in SAMPLE_GROUPS.items():
            path = os.path.join(evalset_dir, f"eval_{set_name}.jsonl")
            if not os.path.isfile(path):
                log.warning("没有 %s，示例分组 %s 不可用", path, key)
                continue
            with open(path, encoding="utf-8") as f:
                for line in f:
                    d = json.loads(line)
                    if label is not None and int(d["label"]) != label:
                        continue
                    if augment is not None and d.get("augment") != augment:
                        continue
                    self.groups[key].append({"text": d["text"], "label": int(d["label"]),
                                             "augment": d.get("augment", "none"), "set": set_name,
                                             "source": d.get("source"), "scenario": d.get("scenario")})
        log.info("示例：%s", {k: len(v) for k, v in self.groups.items()})

    def summary(self) -> list[dict]:
        """
        各分组的展示名与条数
        @return [{key, title, count}]
        """
        return [{"key": k, "title": SAMPLE_GROUPS[k][0], "count": len(v)} for k, v in self.groups.items()]

    def draw(self, key: str) -> dict | None:
        """
        随机抽一条
        @param key 分组键
        @return 样本字典；分组不存在或为空时 None
        """
        pool = self.groups.get(key)
        return dict(self.rng.choice(pool), group=SAMPLE_GROUPS[key][0]) if pool else None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def make_handler(predictor: Predictor, info: list[dict], samples: SamplePool) -> type[BaseHTTPRequestHandler]:
    """
    生成请求处理类（闭包持有模型与示例池）
    @param predictor 推理器
    @param info 模型展示信息
    @param samples 示例池
    @return BaseHTTPRequestHandler 子类
    """

    class Handler(BaseHTTPRequestHandler):
        """GET / 页面；GET /api/info；GET /api/sample?kind=；POST /api/predict"""

        def log_message(self, fmt: str, *args: Any) -> None:
            """静默默认访问日志（不在控制台刷屏，也不记录请求内容）"""

        def _send(self, status: int, body: bytes, ctype: str) -> None:
            """
            写响应
            @param status HTTP 状态码
            @param body 响应体
            @param ctype Content-Type
            """
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Any, status: int = HTTPStatus.OK) -> None:
            """
            写 JSON 响应
            @param obj 可序列化对象
            @param status HTTP 状态码
            """
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            """处理 GET"""
            url = urlparse(self.path)
            if url.path in ("/", "/index.html"):
                with open(INDEX_HTML, "rb") as f:
                    self._send(HTTPStatus.OK, f.read(), "text/html; charset=utf-8")
            elif url.path == "/favicon.ico":
                self._send(HTTPStatus.NO_CONTENT, b"", "image/x-icon")   # 避免浏览器控制台出现 404
            elif url.path == "/api/info":
                self._json({"models": info, "samples": samples.summary()})
            elif url.path == "/api/sample":
                kind = parse_qs(url.query).get("kind", [""])[0]
                s = samples.draw(kind)
                self._json(s if s else {"error": f"没有示例分组 {kind}"},
                           HTTPStatus.OK if s else HTTPStatus.NOT_FOUND)
            else:
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            """处理 POST /api/predict"""
            if urlparse(self.path).path != "/api/predict":
                self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                text = str(json.loads(self.rfile.read(n) or b"{}").get("text", "")).strip()
            except (ValueError, json.JSONDecodeError):
                self._json({"error": "请求体不是合法 JSON"}, HTTPStatus.BAD_REQUEST)
                return
            if not text:
                self._json({"error": "文本为空"}, HTTPStatus.BAD_REQUEST)
                return
            if len(text) > MAX_TEXT_CHARS:
                self._json({"error": f"文本超过 {MAX_TEXT_CHARS} 字，请截取一段"}, HTTPStatus.BAD_REQUEST)
                return
            try:
                self._json(predictor.predict(text))
            except Exception as e:  # 演示现场不让单次异常打断服务
                log.exception("推理失败")
                self._json({"error": f"推理失败：{e}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    return Handler


def serve(predictor: Predictor, info: list[dict], samples: SamplePool, port: int,
          on_ready: Callable[[ThreadingHTTPServer], None] | None = None) -> None:
    """
    启动服务并阻塞
    @param predictor 推理器
    @param info 模型展示信息
    @param samples 示例池
    @param port 端口
    @param on_ready 服务创建后的回调（测试用，可拿到 server 实例后关闭）
    """
    httpd = ThreadingHTTPServer((HOST, port), make_handler(predictor, info, samples))
    log.info("课程演示已启动：http://%s:%d （仅本机可访问，Ctrl+C 退出）", HOST, port)
    if on_ready:
        on_ready(httpd)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def main() -> None:
    """命令行入口"""
    p = argparse.ArgumentParser(description="课程演示：本机网页交互检测")
    p.add_argument("--model", action="append", required=True,
                   help="名称=checkpoint 路径，可重复给多个做并排对比，如 c3=.../c3-fusion/best.pth")
    p.add_argument("--evalset-dir", default="ml/datasets/text/data/detectrl/evalsets", help="示例文本来源")
    p.add_argument("--threshold-key", default="default_0_5", help="判定阈值：default_0_5（主结果口径）/ youden")
    p.add_argument("--device", default="cpu")
    p.add_argument("--port", type=int, default=7860)
    p.add_argument("--base-model", default=None, help="骨干模型本地路径（可选）")
    p.add_argument("--online", action="store_true", help="允许联网下载分词器 / 骨干（默认只用本地缓存，避免现场卡在下载）")
    p.add_argument("--seed", type=int, default=None, help="示例抽样种子（排练时固定，便于复现同一组示例）")
    args = p.parse_args()

    if not args.online:
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")
    models = load_models(args.model, args.device, args.threshold_key, args.base_model)
    predictor = Predictor(models, args.device)
    serve(predictor, [model_info(m) for m in models], SamplePool(args.evalset_dir, args.seed), args.port)


if __name__ == "__main__":
    main()
