"""
运行元信息：记录一次训练 / 评测 / 打分的代码版本与运行环境，保证结果可追溯
==================================================================

写到产物目录下的 run-meta.json，内容包括 git commit、工作区是否有未提交改动、GPU 型号与显存、
Python / torch / transformers 版本，以及调用方传入的额外字段（种子、耗时等）。
不记录主机名、用户名等身份信息。
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import time

__all__ = ["collect_run_meta", "write_run_meta"]


def _git(args: list[str]) -> str | None:
    """
    在仓库根目录执行只读 git 命令
    @param args git 子命令及参数
    @return 去掉首尾空白的标准输出；git 不可用或不在仓库内时返回 None
    """
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    try:
        r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def collect_run_meta(extra: dict | None = None) -> dict:
    """
    采集当前运行的代码版本与环境信息
    @param extra 调用方附加的字段（如 seed、train_time_sec），同名时覆盖采集值
    @return 可直接 json 序列化的字典
    """
    meta: dict = {
        "git_commit": _git(["rev-parse", "HEAD"]),
        "git_branch": _git(["rev-parse", "--abbrev-ref", "HEAD"]),
        # 只看已跟踪文件：未跟踪的数据 / checkpoint 不算改动
        "git_dirty": None,
        "python": platform.python_version(),
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    status = _git(["status", "--porcelain", "--untracked-files=no"])
    if status is not None:
        meta["git_dirty"] = bool(status)
    try:
        import torch
        meta["torch"] = torch.__version__
        meta["cuda"] = torch.version.cuda
        if torch.cuda.is_available():
            idx = torch.cuda.current_device()
            meta["gpu"] = torch.cuda.get_device_name(idx)
            meta["gpu_mem_gb"] = round(torch.cuda.get_device_properties(idx).total_memory / 1024 ** 3, 1)
            meta["gpu_count"] = torch.cuda.device_count()
            meta["gpu_peak_mem_gb"] = round(torch.cuda.max_memory_allocated(idx) / 1024 ** 3, 2)
        else:
            meta["gpu"] = None
    except ImportError:
        pass
    try:
        import transformers
        meta["transformers"] = transformers.__version__
    except ImportError:
        pass
    # 文体特征在有 / 无 jieba 时数值不同，记录版本便于事后核对（None 表示未安装，走字级退化）
    try:
        import jieba
        meta["jieba"] = getattr(jieba, "__version__", "unknown")
    except ImportError:
        meta["jieba"] = None
    # 大模型底座（课程 f4 系列）才用到的库：只在本次运行实际加载过时记录，不为此额外导入
    for name in ("peft", "bitsandbytes"):
        mod = sys.modules.get(name)
        if mod is not None:
            meta[name] = getattr(mod, "__version__", "unknown")
    meta.update(extra or {})
    return meta


def write_run_meta(out_dir: str, extra: dict | None = None, filename: str = "run-meta.json") -> str:
    """
    采集运行元信息并写入产物目录
    @param out_dir 产物目录，不存在时自动创建
    @param extra 附加字段，见 collect_run_meta
    @param filename 输出文件名
    @return 写入的文件路径
    """
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(collect_run_meta(extra), f, ensure_ascii=False, indent=2, default=str)
    return path
