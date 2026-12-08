"""引擎与上游运行时的底层语义测试。"""

import unittest

from aggregator.engine import EventEngine
from aggregator.scenarios import DEADLINE
from aggregator.trace import TraceEvent
from aggregator.upstream import CallStatus, UpstreamRuntime


class EventEngineTest(unittest.TestCase):

    def test_events_fire_in_time_then_insertion_order(self) -> None:
        engine = EventEngine()
        order = []

        def mk(tag):
            def _cb(_evt):
                order.append((engine.now, tag))
                return []
            return _cb

        engine.schedule(10, mk("b"))
        engine.schedule(5, mk("a"))
        engine.schedule(10, mk("c"))  # 与 b 同刻，按注册顺序
        engine.run()
        self.assertEqual(order, [(5, "a"), (10, "b"), (10, "c")])

    def test_cancelled_event_never_fires(self) -> None:
        engine = EventEngine()
        fired = []
        ev = engine.schedule(5, lambda _e: fired.append(1) or [])
        ev.cancelled = True
        engine.run()
        self.assertEqual(fired, [])

    def test_scheduling_in_the_past_rejected(self) -> None:
        engine = EventEngine()
        engine.schedule(5, lambda _e: [])
        engine.run()
        with self.assertRaises(ValueError):
            engine.schedule(1, lambda _e: [])

    def test_run_horizon_leaves_later_events_pending(self) -> None:
        engine = EventEngine()
        fired = []
        engine.schedule(5, lambda _e: fired.append(5) or [])
        engine.schedule(15, lambda _e: fired.append(15) or [])
        engine.run(horizon=10)
        self.assertEqual(fired, [5])
        engine.run()
        self.assertEqual(fired, [5, 15])


class UpstreamRuntimeTest(unittest.TestCase):

    def _runtime(self):
        engine = EventEngine()
        timeline = []
        rt = UpstreamRuntime(engine, DEADLINE, timeline, lambda rec: None)
        return engine, rt, timeline

    def test_success_charges_full_quota(self) -> None:
        engine, rt, _ = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=30, quota_cost=2.0),
                        required=True)
        engine.run()
        self.assertEqual(rec.status, CallStatus.SUCCESS)
        self.assertEqual(rec.quota_charged, 2.0)
        self.assertFalse(rec.late)

    def test_error_also_charges_full_quota(self) -> None:
        engine, rt, _ = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=30, kind="error",
                                   message="boom"), required=False)
        engine.run()
        self.assertEqual(rec.status, CallStatus.ERROR)
        self.assertEqual(rec.quota_charged, 1.0)

    def test_honored_cancel_charges_nothing(self) -> None:
        engine, rt, _ = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=30, honors_cancel=True),
                        required=False)
        rt.request_cancel(rec, "test")
        engine.run()
        self.assertEqual(rec.status, CallStatus.CANCELED)
        self.assertEqual(rec.quota_charged, 0.0)

    def test_rejected_cancel_still_runs_and_charges(self) -> None:
        engine, rt, _ = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=30, honors_cancel=False,
                                   quota_cost=3.0), required=False)
        rt.request_cancel(rec, "test")
        self.assertEqual(rec.status, CallStatus.CANCELLATION_REJECTED)
        self.assertTrue(rec.in_flight)
        engine.run()
        # 拒收：调用继续跑到原始完成时刻，配额照扣
        self.assertEqual(rec.status, CallStatus.SUCCESS)
        self.assertEqual(rec.finish_time, 30.0)
        self.assertEqual(rec.quota_charged, 3.0)

    def test_double_cancel_is_idempotent(self) -> None:
        engine, rt, timeline = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=30, honors_cancel=False),
                        required=False)
        rt.request_cancel(rec, "first")
        rt.request_cancel(rec, "second")  # 不得重复通知 / 重复日志
        rejects = [e for e in timeline if e["action"] == "cancel_rejected"]
        self.assertEqual(len(rejects), 1)
        engine.run()

    def test_completion_after_deadline_marked_late(self) -> None:
        engine, rt, _ = self._runtime()
        rec = rt.launch(TraceEvent("U", "U", latency=DEADLINE + 20),
                        required=False)
        engine.run()
        self.assertTrue(rec.late)
        self.assertEqual(rec.status, CallStatus.SUCCESS)
        self.assertEqual(rec.quota_charged, 1.0)  # 迟到也全额计费


if __name__ == "__main__":
    unittest.main()
