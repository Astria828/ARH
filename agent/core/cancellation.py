"""Cooperative cancellation for a run and its blocking resources."""

from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock


class RunCancelled(Exception):
    pass


class Cancellation:
    def __init__(self):
        self._requested = Event()
        self._lock = Lock()
        self._callbacks = set()

    @property
    def requested(self):
        return self._requested.is_set()

    def check(self):
        if self.requested:
            raise RunCancelled()

    def cancel(self):
        with self._lock:
            self._requested.set()
            for callback in self._callbacks:
                try:
                    callback()
                except (OSError, RuntimeError, ValueError):
                    # The worker still owns the resource until it exits.
                    continue

    @contextmanager
    def resource(self, stop):
        with self._lock:
            self.check()
            self._callbacks.add(stop)
        try:
            yield
        finally:
            with self._lock:
                self._callbacks.discard(stop)


current_cancellation: ContextVar[Cancellation | None] = ContextVar("run_cancellation", default=None)


def check_cancelled():
    cancellation = current_cancellation.get()
    if cancellation is not None:
        cancellation.check()
