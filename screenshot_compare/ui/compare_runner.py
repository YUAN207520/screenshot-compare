"""后台对比任务：逐对计算差异并缓存。"""
from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, QRunnable, QThreadPool, Signal

from ..core.diff_engine import DiffParams, DiffResult, compute_diff
from ..core.image_loader import ImagePair, load_pair


@dataclass
class CompareOutcome:
    pair_index: int
    result: Optional[DiffResult]
    error: str
    from_cache: bool = False
    generation: int = 0
    # 配对身份快照 (a 路径, b 路径)：重建配对后索引可能指向不同的图，
    # 用路径确认结果确实属于当前那一对，避免旧结果写错位置。
    pair_paths: Tuple[str, str] = ("", "")


class _ResultCache:
    """跨工作线程共享的结果缓存，带锁保护。

    QThreadPool 的多个 worker 会并发 get/put；裸 dict 的"先查后算再写"
    不是原子操作，同一 key 会被重复计算并互相覆盖。这里用锁保证读改写
    的原子性，并额外登记"计算中"的 key，避免并发任务重复算同一张图。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: Dict[Tuple, DiffResult] = {}
        self._inflight: set = set()

    def get(self, key: Tuple) -> Optional[DiffResult]:
        with self._lock:
            return self._data.get(key)

    def try_begin(self, key: Tuple) -> bool:
        """声明要计算该 key；返回 False 表示别的线程已在算，应放弃。"""
        with self._lock:
            if key in self._data:
                return False
            if key in self._inflight:
                return False
            self._inflight.add(key)
            return True

    def put(self, key: Tuple, result: DiffResult) -> None:
        with self._lock:
            self._data[key] = result
            self._inflight.discard(key)

    def end(self, key: Tuple) -> None:
        """计算失败时释放占位，允许后续重试。"""
        with self._lock:
            self._inflight.discard(key)

    def invalidate(self, key: Tuple) -> None:
        """丢弃单个 key 的缓存，强制下次重新计算。"""
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()
            self._inflight.clear()


class CompareSignals(QObject):
    one_done = Signal(object)  # CompareOutcome
    progress = Signal(int, int, str)  # done, total, name


class _CompareTask(QRunnable):
    def __init__(self, signals: CompareSignals, pair_index: int, pair: ImagePair,
                 params: DiffParams, cache: _ResultCache,
                 generation: int = 0,
                 cancel_token: Optional[threading.Event] = None) -> None:
        super().__init__()
        self.signals = signals
        self.pair_index = pair_index
        self.pair = pair
        self.params = params
        self.cache = cache
        self.generation = generation
        self.cancel_token = cancel_token or threading.Event()
        self.pair_paths: Tuple[str, str] = (
            pair.a.path if pair.a else "", pair.b.path if pair.b else "")

    def _emit_done(self, outcome: "CompareOutcome") -> None:
        """安全 emit：窗口已关闭导致 C++ 对象销毁时不再崩溃。

        Qt 只会吞掉 Python 异常，但访问已析构的 QObject 会直接在 C++ 层
        崩溃。关闭窗口后后台任务仍可能执行到这里，必须显式防护。
        """
        try:
            self.signals.one_done.emit(outcome)
        except RuntimeError:
            pass

    def run(self) -> None:
        key = None
        begun = False
        if self.cancel_token.is_set():
            # 批次已取消：QThreadPool.clear() 只能清掉排队任务，已经在
            # 线程池里等着的任务仍在队列中，这里立刻退出，避免白算。
            return
        try:
            if not self.pair.is_comparable:
                self._emit_done(CompareOutcome(
                    self.pair_index, None, "A 组或 B 组缺少对应文件",
                    generation=self.generation,
                    pair_paths=self.pair_paths))
                return
            key = self._cache_key()
            cached = self.cache.get(key)
            if cached is not None:
                self._emit_done(CompareOutcome(
                    self.pair_index, cached, "", from_cache=True,
                    generation=self.generation,
                    pair_paths=self.pair_paths))
                return
            if not self.cache.try_begin(key):
                # 另一线程正在算同一张图：直接返回，等它写缓存后本批已结束
                self._emit_done(CompareOutcome(
                    self.pair_index, None, "同一图片正在计算，已跳过",
                    generation=self.generation,
                    pair_paths=self.pair_paths))
                return
            begun = True
            img_a, img_b = load_pair(self.pair.a.path, self.pair.b.path)
            result = compute_diff(img_a, img_b, self.params,
                                  path_b=self.pair.b.path if self.pair.b else "")
            if result.status == "ok":
                self.cache.put(key, result)
            self._emit_done(CompareOutcome(
                self.pair_index, result, "", generation=self.generation,
                pair_paths=self.pair_paths))
        except Exception as exc:  # 单对失败不中断整批
            self._emit_done(CompareOutcome(
                self.pair_index, None, f"读取或对比失败：{exc}",
                generation=self.generation,
                pair_paths=self.pair_paths))
        finally:
            if begun and key is not None:
                self.cache.end(key)

    def _cache_key(self) -> Tuple:
        a_path = self.pair.a.path if self.pair.a else ""
        b_path = self.pair.b.path if self.pair.b else ""
        try:
            a_mtime = os.path.getmtime(a_path) if a_path else 0
            b_mtime = os.path.getmtime(b_path) if b_path else 0
        except OSError:
            a_mtime = b_mtime = 0
        return (a_path, a_mtime, b_path, b_mtime, self.params.signature())


class CompareRunner(QObject):
    """管理一次批量对比（每对可带独立参数）。"""

    one_done = Signal(object)
    all_done = Signal(int, int)
    progress = Signal(int, int, str)
    finished = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(max(2, min(8, os.cpu_count() or 4)))
        self._cache = _ResultCache()
        self._remaining = 0
        self._done = 0
        self._total = 0
        self._running = False
        self._generation = 0
        self._signals: Optional[CompareSignals] = None
        self._cancel_token = threading.Event()

    @property
    def running(self) -> bool:
        return self._running

    def invalidate_cache(self) -> None:
        self._cache.clear()

    def start(self, tasks: List[Tuple[int, ImagePair, DiffParams]]) -> None:
        """tasks: [(pair_index, pair, params)]"""
        if self._running:
            self.cancel()
        self._generation += 1
        self._remaining = len(tasks)
        self._done = 0
        self._total = len(tasks)
        if not tasks:
            self._running = False
            self.all_done.emit(0, 0)
            self.finished.emit()
            return
        self._running = True
        self._cancel_token = threading.Event()
        signals = CompareSignals(self)
        signals.one_done.connect(self._on_one_done)
        self._signals = signals
        gen = self._generation
        for pair_index, pair, params in tasks:
            self._pool.start(_CompareTask(
                signals, pair_index, pair, params, self._cache, gen,
                self._cancel_token))

    def cancel(self, blocking: bool = False) -> None:
        """取消当前批次。已排队/未开始的任务会在 run() 开头立刻退出。"""
        self._running = False
        self._generation += 1
        self._remaining = 0
        self._cancel_token.set()
        self._pool.clear()
        if blocking:
            self._pool.waitForDone(2000)

    def _on_one_done(self, outcome: CompareOutcome) -> None:
        if self._remaining <= 0 or outcome.generation != self._generation:
            return
        self._done += 1
        self._remaining -= 1
        self.one_done.emit(outcome)
        self.progress.emit(self._done, self._total, "")
        if self._remaining <= 0:
            self._running = False
            self.all_done.emit(self._done, self._total)
            self.finished.emit()