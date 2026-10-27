from __future__ import annotations

import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from engine.check_round import (
    current_round,
    diagnostic_round,
    round_cached,
    submit_in_round,
    timed_call,
)


class CheckRoundTests(unittest.TestCase):
    def test_same_key_is_computed_once_across_real_threads(self) -> None:
        calls = 0
        call_lock = threading.Lock()
        release = threading.Event()

        @round_cached
        def collect() -> object:
            nonlocal calls
            with call_lock:
                calls += 1
            release.wait(1)
            return object()

        @diagnostic_round("并发检查")
        def run(cfg, log):
            with ThreadPoolExecutor(max_workers=8) as executor:
                futures = [submit_in_round(executor, collect) for _ in range(8)]
                time.sleep(0.05)
                release.set()
                values = [future.result(timeout=1) for future in futures]
            return {"values": values}

        result = run({}, lambda message: None)
        self.assertEqual(calls, 1)
        self.assertTrue(all(value is result["values"][0] for value in result["values"]))

    def test_different_keys_compute_in_parallel(self) -> None:
        first_started = threading.Event()
        second_started = threading.Event()

        def first() -> bool:
            first_started.set()
            return second_started.wait(0.75)

        def second() -> bool:
            second_started.set()
            return first_started.wait(0.75)

        @diagnostic_round("并行检查")
        def run(cfg, log):
            round_state = current_round()
            assert round_state is not None
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [
                    submit_in_round(executor, round_state.cached, "first", first),
                    submit_in_round(executor, round_state.cached, "second", second),
                ]
                values = [future.result(timeout=1) for future in futures]
            return {"values": values}

        self.assertEqual(run({}, lambda message: None)["values"], [True, True])

    def test_each_round_has_fresh_cache(self) -> None:
        calls = 0

        @round_cached
        def collect() -> int:
            nonlocal calls
            calls += 1
            return calls

        @diagnostic_round("新鲜度检查")
        def run(cfg, log):
            return {"values": (collect(), collect())}

        first = run({}, lambda message: None)
        second = run({}, lambda message: None)
        self.assertEqual(first["values"], (1, 1))
        self.assertEqual(second["values"], (2, 2))

    def test_failed_computation_is_not_cached(self) -> None:
        calls = 0

        @round_cached
        def collect() -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise ValueError("temporary")
            return calls

        @diagnostic_round("重试检查")
        def run(cfg, log):
            with self.assertRaisesRegex(ValueError, "temporary"):
                collect()
            return {"value": collect()}

        self.assertEqual(run({}, lambda message: None)["value"], 2)
        self.assertEqual(calls, 2)

    def test_invalidate_forces_a_fresh_value_in_the_same_round(self) -> None:
        calls = 0

        @diagnostic_round("失效检查")
        def run(cfg, log):
            nonlocal calls
            round_state = current_round()
            assert round_state is not None

            def collect() -> int:
                nonlocal calls
                calls += 1
                return calls

            before = round_state.cached("collector", collect)
            round_state.invalidate("collector")
            after = round_state.cached("collector", collect)
            return {"values": (before, after)}

        self.assertEqual(run({}, lambda message: None)["values"], (1, 2))

    def test_round_cached_calls_directly_outside_a_round(self) -> None:
        calls = 0

        @round_cached
        def collect() -> int:
            nonlocal calls
            calls += 1
            return calls

        self.assertEqual((collect(), collect()), (1, 2))
        self.assertIsNone(current_round())

    def test_timed_call_records_and_logs_even_when_function_raises(self) -> None:
        logs: list[str] = []

        def fail() -> None:
            raise RuntimeError("boom")

        @diagnostic_round("异常检查")
        def run(cfg, log):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                timed_call("失败阶段", log, fail)
            return {"ok": True}

        result = run({}, logs.append)
        self.assertIsInstance(result["timings"]["失败阶段"], float)
        self.assertIsInstance(result["timings"]["total"], float)
        json.dumps(result["timings"])
        self.assertTrue(any(message.startswith("[耗时] 失败阶段：") for message in logs))
        self.assertTrue(any(message.startswith("[耗时] 异常检查：") for message in logs))

    def test_entry_exception_is_logged_and_not_swallowed(self) -> None:
        logs: list[str] = []

        @diagnostic_round("入口失败")
        def run(cfg, log):
            raise LookupError("missing")

        with self.assertRaisesRegex(LookupError, "missing"):
            run({}, logs.append)
        self.assertIsNone(current_round())
        self.assertTrue(any(message.startswith("[耗时] 入口失败：") for message in logs))

    def test_nested_rounds_are_isolated_and_restore_outer_round(self) -> None:
        calls = 0

        @round_cached
        def collect() -> int:
            nonlocal calls
            calls += 1
            return calls

        @diagnostic_round("内层")
        def inner(cfg, log):
            return {"values": (collect(), collect()), "round": current_round()}

        @diagnostic_round("外层")
        def outer(cfg, log):
            outer_round = current_round()
            before = collect()
            nested = inner(cfg, log)
            after = collect()
            return {
                "before": before,
                "after": after,
                "nested": nested,
                "outer_restored": current_round() is outer_round,
            }

        result = outer({}, lambda message: None)
        self.assertEqual((result["before"], result["after"]), (1, 1))
        self.assertEqual(result["nested"]["values"], (2, 2))
        self.assertTrue(result["outer_restored"])
        self.assertIsNot(result["nested"]["round"], None)
        self.assertIsNone(current_round())


if __name__ == "__main__":
    unittest.main()
