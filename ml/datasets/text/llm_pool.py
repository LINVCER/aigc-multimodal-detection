"""
大模型批量调用的并发执行器
==========================

generate_thesis_domain / llm_trim 共用：工作线程只调接口，结果按完成顺序交回调用方（主线程）统一处理和写文件；
在途任务限制在 workers × window 以内，十万级输入也不会一次堆满内存。

熔断：最近 breaker 次调用里失败超过 max_fail 比例就停止派发并抛 CircuitOpen。额度用完、密钥失效、
接口持续限流时，不会让并发把剩下的输入全部刷成失败；处理好后用 --resume 续跑。
"""
from __future__ import annotations

from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from typing import Callable, Iterable, Iterator


class CircuitOpen(RuntimeError):
    """近期失败率过高，已停止派发。"""


def bounded_map(fn: Callable, items: Iterable, workers: int, window: int = 4,
                breaker: int = 50, max_fail: float = 0.5) -> Iterator[tuple]:
    """
    并发执行 fn(item)，按完成顺序产出 (item, 结果, 异常)，二者恰有一个为 None。
    @param fn 在工作线程里执行的调用，只应做网络请求
    @param items 输入，惰性消费
    @param workers 并发数
    @param window 在途任务上限 = workers × window
    @param breaker 熔断统计的最近调用数
    @param max_fail 最近 breaker 次里失败占比超过即熔断
    @return 迭代器
    """
    workers = max(1, workers)
    recent: deque = deque(maxlen=breaker)
    it = iter(items)
    ex = ThreadPoolExecutor(workers)
    pending: dict = {}

    def fill() -> None:
        while len(pending) < workers * window:
            try:
                item = next(it)
            except StopIteration:
                return
            pending[ex.submit(fn, item)] = item

    try:
        fill()
        while pending:
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                item = pending.pop(fut)
                exc = fut.exception()
                recent.append(exc is not None)
                yield item, (None if exc else fut.result()), exc
            if len(recent) == breaker and sum(recent) / breaker > max_fail:
                raise CircuitOpen(f"最近 {breaker} 次调用失败 {sum(recent)} 次，已停止；检查额度 / 密钥 / 限流后 --resume 续跑")
            fill()
    finally:
        ex.shutdown(wait=True, cancel_futures=True)


def _selftest() -> None:
    """并发结果齐全、在途数受控、持续失败会熔断。"""
    import threading
    import time

    live = peak = 0
    lock = threading.Lock()

    def slow(x: int) -> int:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        time.sleep(0.005)
        with lock:
            live -= 1
        if x % 10 == 3:
            raise ValueError("偶发失败")
        return x * 2

    out = list(bounded_map(slow, range(200), workers=8))
    assert sorted(i for i, _, _ in out) == list(range(200))
    assert all(r == i * 2 for i, r, e in out if e is None) and sum(e is not None for _, _, e in out) == 20
    assert peak <= 8, peak

    def broken(x: int) -> int:
        raise ConnectionError("额度用完")

    seen = 0
    try:
        for _ in bounded_map(broken, range(10_000), workers=4, breaker=20):
            seen += 1
        raise AssertionError("应当熔断")
    except CircuitOpen:
        pass
    assert seen < 100, seen
    print(f"llm_pool selftest ok：200 条并发结果齐全，峰值并发 {peak}，持续失败 {seen} 次后熔断")


if __name__ == "__main__":
    _selftest()
