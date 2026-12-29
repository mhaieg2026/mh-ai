"""العامل: the thread that runs queued tasks inside the service.

The page has no part in this. A task is written to the database, this thread
claims it, and the answer is written back - whether the browser is open, closed,
or on another continent. When the host puts the process to sleep (free plan:
after ~15 quiet minutes) the task stays queued or keeps its lease, and the next
process - this one after a restart, or one woken by the free cron - carries on.

Two things wake it: a new task (`wake()`), and its own timer as a safety net.
"""

from __future__ import annotations

import logging
import threading

from . import queue
from .config import settings

log = logging.getLogger("mh_ai.worker")

TASKS_PER_ROUND = 3


class TaskWorker:
    def __init__(self, interval_s: float | None = None) -> None:
        self.interval_s = float(
            interval_s if interval_s is not None else settings.worker_interval_seconds
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run, name="mh-ai-worker", daemon=True
            )
            self._thread.start()
            log.info("task worker started (every %ss)", self.interval_s)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=5)
        self._thread = None

    def wake(self) -> None:
        """Something new is in the queue: look now instead of on the next tick."""
        self._wake.set()

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ work
    def round(self) -> list[str]:
        """One pass: pick up tasks whose worker died, then drain the queue."""
        try:
            queue.requeue_stale()
        except Exception:  # noqa: BLE001
            log.exception("requeue pass failed")
        try:
            return queue.drain(limit=TASKS_PER_ROUND)
        except Exception:  # noqa: BLE001
            log.exception("drain pass failed")
            return []

    def _run(self) -> None:
        # A task left queued by a previous process runs now, not in an interval.
        self.round()
        while not self._stop.is_set():
            self._wake.wait(self.interval_s)
            self._wake.clear()
            if self._stop.is_set():
                break
            self.round()
        log.info("task worker stopped")


_worker: TaskWorker | None = None
_guard = threading.Lock()


def get_worker() -> TaskWorker:
    global _worker
    with _guard:
        if _worker is None:
            _worker = TaskWorker()
        return _worker


def start() -> None:
    if not settings.worker_enabled:
        log.info("task worker disabled by settings")
        return
    get_worker().start()


def stop() -> None:
    global _worker
    with _guard:
        worker, _worker = _worker, None
    if worker is not None:
        worker.stop()


def wake() -> None:
    """Safe to call from a request: never starts a second thread by accident."""
    if not settings.worker_enabled:
        return
    get_worker().wake()
