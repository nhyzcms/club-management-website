"""AI 审核的进程内有界队列（队列缓冲）。

为什么不用「每个任务一条线程 + Semaphore」：线程数随突发投稿线性增长，
只是把等待堆在调度器里。这里改成固定数量 worker + 有界 ``queue.Queue``：
任务在队列里排队缓冲；队列满了由调用方立刻转人工兜底，不丢任务。

- 进程内队列：与原来的 daemon 线程同生命周期；worker 重启后遗留的
  ``ai_pending`` 仍由各模块的 sweep / 重试入口兜底转人工；
- worker 每处理完一条任务显式关闭 ORM 连接（线程内连接不能泄漏）。
"""
from __future__ import annotations

import logging
import queue
import threading

logger = logging.getLogger(__name__)


class BoundedWorkerPool:
    def __init__(self, *, name: str, workers: int, maxsize: int, handler) -> None:
        self.name = name
        self.workers = max(1, int(workers))
        self._maxsize = max(1, int(maxsize))
        self._handler = handler
        self._queue: queue.Queue = queue.Queue(maxsize=self._maxsize)
        self._lock = threading.Lock()
        self._started = False
        self._threads: list[threading.Thread] = []

    @property
    def pending(self) -> int:
        """当前排队等待的任务数（测试 / 观测用）。"""
        return self._queue.qsize()

    def _ensure_started(self) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
            for index in range(self.workers):
                thread = threading.Thread(
                    target=self._loop,
                    name=f"{self.name}-{index}",
                    daemon=True,
                )
                thread.start()
                self._threads.append(thread)

    def submit(self, item) -> bool:
        """入队；队列已满返回 False（由调用方决定转人工等兜底）。"""
        self._ensure_started()
        try:
            self._queue.put_nowait(item)
            return True
        except queue.Full:
            return False

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                self._handler(item)
            except Exception:  # noqa: BLE001 —— worker 不能因单条任务异常退出
                logger.exception("AI 审核队列任务异常（%s）", self.name)
            finally:
                self._queue.task_done()
                try:
                    from django.db import connection

                    connection.close()
                except Exception:  # noqa: BLE001
                    pass
