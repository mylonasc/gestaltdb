"""Async prefetch utilities for sampler batches."""

from __future__ import annotations

from collections import deque
from queue import Empty
from threading import Condition, Event, Thread, current_thread
from types import TracebackType
from typing import Callable, Generic, TypeVar


T = TypeVar("T")


class AsyncBatchFeeder(Generic[T]):
    """Run a single producer in order. StopIteration ends a finite epoch.

    Use as a context manager to cancel on early exit. A slot is reserved
    before calling the producer, so max_prefetch includes work in flight.
    """

    def __init__(self, producer: Callable[[], T], *, max_prefetch: int = 2) -> None:
        if max_prefetch < 1:
            raise ValueError("max_prefetch must be at least 1")
        self.producer = producer
        self._limit = max_prefetch
        self._items: deque[T] = deque()
        self._changed = Condition()
        self._error: BaseException | None = None
        self._done = False
        self.stop_event = Event()
        self.thread: Thread | None = None

    def start(self) -> "AsyncBatchFeeder[T]":
        """Start the background producer thread."""
        with self._changed:
            if self.thread is not None and self.thread.is_alive():
                if self.stop_event.is_set():
                    raise RuntimeError('previous producer still stopping')
                return self
            if self._items or self._error is not None:
                raise RuntimeError('drain or stop the previous epoch first')
            self.stop_event.clear()
            self._done = False
            self.thread = Thread(target=self._run, daemon=True)
            self.thread.start()
        return self

    def stop(self) -> None:
        """Signal the producer to stop and unblock waiting consumers."""
        with self._changed:
            self.stop_event.set()
            self._items.clear()
            self._error = None
            self._changed.notify_all()
            worker = self.thread
        if worker is not None and worker is not current_thread():
            worker.join(timeout=5)

    def __iter__(self) -> "AsyncBatchFeeder[T]":
        return self

    def __next__(self) -> T:
        return self.get()

    def get(self, timeout: float | None = None) -> T:
        """Return the next prefetched batch, raising producer errors inline."""
        with self._changed:
            if self.thread is None:
                raise RuntimeError('start the feeder before consuming batches')
            if not self._changed.wait_for(
                lambda: bool(self._items) or self._done or self.stop_event.is_set(), timeout
            ):
                raise Empty
            if self.stop_event.is_set():
                raise RuntimeError('async batch feeder stopped')
            if self._items:
                item = self._items.popleft()
                self._changed.notify_all()
                return item
            if self._error is not None:
                error, self._error = self._error, None
                raise error
            raise StopIteration

    def __enter__(self) -> "AsyncBatchFeeder[T]":
        return self.start()

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None) -> None:
        self.stop()

    def _run(self) -> None:
        failure = None
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: len(self._items) < self._limit or self.stop_event.is_set())
                    if self.stop_event.is_set():
                        return
                item = self.producer()
                with self._changed:
                    if self.stop_event.is_set():
                        return
                    self._items.append(item)
                    self._changed.notify_all()
                del item
        except StopIteration:
            pass
        except BaseException as exc:
            failure = exc
        finally:
            with self._changed:
                if not self.stop_event.is_set():
                    self._error = failure
                self._done = True
                self._changed.notify_all()
