from __future__ import annotations

from concurrent.futures import Executor, Future
from contextvars import ContextVar, copy_context
from functools import wraps
from threading import Lock
from time import perf_counter
from typing import Any, Callable, Hashable, TypeVar, cast


T = TypeVar("T")
R = TypeVar("R")


class DiagnosticRound:
    """State shared by read-only checks performed in one diagnostic pass."""

    def __init__(self, label: str):
        self.label = label
        self._lock = Lock()
        self._cache: dict[Hashable, Future[Any]] = {}
        self._timings: dict[str, float] = {}

    def cached(self, key: Hashable, factory: Callable[[], T]) -> T:
        """Return one shared result per key, without serializing different keys."""
        with self._lock:
            pending = self._cache.get(key)
            if pending is None:
                pending = Future()
                self._cache[key] = pending
                owner = True
            else:
                owner = False

        if not owner:
            return cast(T, pending.result())

        try:
            value = factory()
        except BaseException as exc:
            with self._lock:
                if self._cache.get(key) is pending:
                    del self._cache[key]
            pending.set_exception(exc)
            raise
        else:
            pending.set_result(value)
            return value

    def invalidate(self, key: Hashable) -> None:
        with self._lock:
            self._cache.pop(key, None)

    def record_timing(self, phase: str, seconds: float) -> None:
        with self._lock:
            self._timings[phase] = self._timings.get(phase, 0.0) + seconds

    def timing_metadata(self, total: float) -> dict[str, float]:
        with self._lock:
            timings = dict(self._timings)
        timings["total"] = float(total)
        return timings


_CURRENT_ROUND: ContextVar[DiagnosticRound | None] = ContextVar(
    "diagnostic_round", default=None
)


def current_round() -> DiagnosticRound | None:
    return _CURRENT_ROUND.get()


def _entry_log(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Callable[[str], Any]:
    log = kwargs.get("log")
    if log is None and len(args) >= 2:
        log = args[1]
    if not callable(log):
        raise TypeError("diagnostic_round entry point requires a callable log argument")
    return log


def diagnostic_round(label: str) -> Callable[[Callable[..., R]], Callable[..., R]]:
    """Run an entry point in a fresh diagnostic round and attach timing metadata."""

    def decorate(fn: Callable[..., R]) -> Callable[..., R]:
        @wraps(fn)
        def wrapped(*args: Any, **kwargs: Any) -> R:
            log = _entry_log(args, kwargs)
            round_state = DiagnosticRound(label)
            token = _CURRENT_ROUND.set(round_state)
            started = perf_counter()
            total: float | None = None
            try:
                result = fn(*args, **kwargs)
                total = perf_counter() - started
                if not isinstance(result, dict):
                    raise TypeError("diagnostic_round entry point must return a dict")
                result["timings"] = round_state.timing_metadata(total)
                return result
            finally:
                if total is None:
                    total = perf_counter() - started
                try:
                    log(f"[耗时] {label}：{total:.2f} 秒")
                finally:
                    _CURRENT_ROUND.reset(token)

        return wrapped

    return decorate


def round_cached(fn: Callable[[], T]) -> Callable[[], T]:
    """Cache a no-argument read-only collector for the current round only."""
    key = object()

    @wraps(fn)
    def wrapped() -> T:
        round_state = current_round()
        if round_state is None:
            return fn()
        return round_state.cached(key, fn)

    return wrapped


def timed_call(
    phase: str,
    log: Callable[[str], Any],
    fn: Callable[..., T],
    *args: Any,
    **kwargs: Any,
) -> T:
    started = perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        seconds = perf_counter() - started
        round_state = current_round()
        if round_state is not None:
            round_state.record_timing(phase, seconds)
        log(f"[耗时] {phase}：{seconds:.2f} 秒")


def submit_in_round(
    executor: Executor,
    fn: Callable[..., T],
    *args: Any,
    **kwargs: Any,
) -> Future[T]:
    context = copy_context()
    return executor.submit(context.run, fn, *args, **kwargs)
