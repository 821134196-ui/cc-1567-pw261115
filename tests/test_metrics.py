"""批量轨迹对比、公平性、指标口径与重试成功路径的测试。"""

import unittest

from aggregator.metrics import (
    build_metrics,
    simulate,
    summarize,
)
from aggregator.scenarios import (
    DEADLINE,
    batch_suite,
    ev,
    make_manual_plan,
)
from aggregator.strategy import AdaptiveReallocationStrategy, FixedDeadlineStrategy
from aggregator.trace import TraceEvent
from aggregator.upstream import CallStatus


class TraceFairnessTest(unittest.TestCase):
    """两种策略必须面对完全相同的轨迹，对比才有意义。"""

    def test_same_plans_consumed_by_both_strategies(self):
        plans = batch_suite(count=50, seed=42)
        fixed = simulate(FixedDeadlineStrategy, plans)
        adaptive = simulate(AdaptiveReallocationStrategy, plans)

        self.assertEqual(len(fixed), len(adaptive))
        for fr, ar in zip(fixed, adaptive):
            # 主尝试的调用集合一致（自适应可能额外有重试）
            fixed_ids = {i.record.call_id for i in fr.accounting
                         if i.record.attempt == 0}
            adaptive_primary = {i.record.call_id for i in ar.accounting
                                if i.record.attempt == 0}
            self.assertEqual(fixed_ids, adaptive_primary)
            # 每个主尝试的发起时刻与轨迹预定完成时刻相同（实际完成时刻
            # 允许不同：自适应策略可能提前取消调用）
            for call_id in fixed_ids:
                f_rec = next(i.record for i in fr.accounting
                             if i.record.call_id == call_id)
                a_rec = next(i.record for i in ar.accounting
                             if i.record.call_id == call_id)
                self.assertEqual(f_rec.launched_at, a_rec.launched_at)
                trace = fr.plan.traces[f_rec.upstream]
                self.assertEqual(
                    f_rec.launched_at + trace.latency,
                    a_rec.launched_at + trace.latency,
                )

    def test_generation_is_reproducible_with_seed(self):
        a = batch_suite(count=20, seed=7)
        b = batch_suite(count=20, seed=7)
        for pa, pb in zip(a, b):
            self.assertEqual(
                [(u, t.latency, t.kind, t.honors_cancel)
                 for u, t in pa.traces.items()],
                [(u, t.latency, t.kind, t.honors_cancel)
                 for u, t in pb.traces.items()],
            )


class BatchComparisonTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.plans = batch_suite(count=300, seed=20261208)
        cls.fixed = summarize(
            simulate(FixedDeadlineStrategy, cls.plans),
            FixedDeadlineStrategy.name,
        )
        cls.adaptive = summarize(
            simulate(AdaptiveReallocationStrategy, cls.plans),
            AdaptiveReallocationStrategy.name,
        )

    def test_adaptive_completes_more_required_requests(self):
        # 重试机制带来的完成率增益必须为正
        self.assertGreater(self.adaptive.completion_rate,
                           self.fixed.completion_rate)
        self.assertGreater(self.adaptive.successes, self.fixed.successes)
        self.assertGreater(self.adaptive.retries_launched, 0)
        self.assertEqual(self.fixed.retries_launched, 0)

    def test_fixed_strategy_never_finalizes_early(self):
        self.assertEqual(self.fixed.early_finalized, 0)
        self.assertGreater(self.adaptive.early_finalized, 0)

    def test_quota_books_balance(self):
        for m in (self.fixed, self.adaptive):
            # 总配额 = 有效 + 白跑（回收的配额不计入总消耗）
            self.assertAlmostEqual(
                m.total_quota, m.used_quota + m.wasted_quota, places=6
            )
            reason_sum = sum(m.waste_by_reason.values())
            self.assertAlmostEqual(reason_sum, m.wasted_quota, places=6)

    def test_adaptive_wastes_less_quota_overall(self):
        self.assertLess(self.adaptive.wasted_quota, self.fixed.wasted_quota)
        self.assertLess(self.adaptive.waste_ratio, self.fixed.waste_ratio)

    def test_late_data_equally_unavoidable_for_both(self):
        # 非 honoring 上游的迟到成功谁也拦不住：两个桶必须相等，
        # 防止自适应“悄悄”把不可避免的白跑藏起来
        self.assertEqual(
            self.fixed.waste_by_reason["late_success"],
            self.adaptive.waste_by_reason["late_success"],
        )
        self.assertGreater(self.fixed.waste_by_reason["late_success"], 0)


class RetrySuccessPathTest(unittest.TestCase):
    """自适应重试在剩余期限足够时必须能救活请求。"""
    def _plan(self):
        events = [
            ev("R1", 30),
            ev("R2", 20, kind="error", message="boom"),
            ev("O1", 25),
        ]
        backup = TraceEvent(call_id="R2#r1", upstream="R2", latency=40,
                            kind="success", attempt=1)
        return make_manual_plan(
            request_id=99,
            deadline=DEADLINE,
            events=events,
            required=["R1", "R2"],
            optional=["O1"],
            backups={"R2": [backup]},
            description="重试可在期限内完成",
        )

    def test_adaptive_retry_recovers_request(self):
        result = build_metrics(AdaptiveReallocationStrategy().execute(self._plan()))
        self.assertTrue(result.success)
        retry = next(i for i in result.accounting
                     if i.record.call_id == "R2#r1").record
        self.assertEqual(retry.status, CallStatus.SUCCESS)
        self.assertEqual(retry.finish_time, 60.0)  # t=20 报错 + 40 延迟
        self.assertTrue(any(
            e["action"] == "reallocate_retry" for e in result.timeline
        ))

    def test_fixed_strategy_fails_same_plan(self):
        result = build_metrics(FixedDeadlineStrategy().execute(self._plan()))
        self.assertFalse(result.success)
        self.assertEqual(result.used_quota, 0.0)


class MultipleBackoffRetryTest(unittest.TestCase):
    """连续失败时按游标依次消耗备用尝试，直到成功或无牌可打。"""

    def _plan(self):
        events = [
            ev("R1", 10),
            ev("R2", 10, kind="error", message="e1"),
        ]
        backups = [
            TraceEvent("R2#r1", "R2", latency=15, kind="error",
                       message="e2", attempt=1),
            TraceEvent("R2#r2", "R2", latency=20, kind="success", attempt=2),
        ]
        return make_manual_plan(
            request_id=98, deadline=DEADLINE, events=events,
            required=["R1", "R2"], optional=[],
            backups={"R2": backups}, description="两次重试后成功",
        )

    def test_second_backup_recovers(self):
        result = build_metrics(AdaptiveReallocationStrategy().execute(self._plan()))
        self.assertTrue(result.success)
        ids = {i.record.call_id for i in result.accounting}
        self.assertEqual(ids, {"R1", "R2", "R2#r1", "R2#r2"})
        retry2 = next(i.record for i in result.accounting
                      if i.record.call_id == "R2#r2")
        self.assertEqual(retry2.status, CallStatus.SUCCESS)
        # t=10 主尝试报错 -> r1 t=25 报错 -> r2 t=45 成功
        self.assertEqual(retry2.finish_time, 45.0)
        # 前两次 R2 尝试的配额都是白跑，第三次才有效
        r2_waste = [i for i in result.accounting
                    if i.record.upstream == "R2" and i.wasted]
        self.assertEqual(len(r2_waste), 2)


class DeadlineEdgeTest(unittest.TestCase):

    def test_success_exactly_at_deadline_is_on_time(self):
        events = [ev("R1", DEADLINE), ev("O1", 10)]
        plan = make_manual_plan(0, DEADLINE, events, ["R1"], ["O1"])
        for cls in (FixedDeadlineStrategy, AdaptiveReallocationStrategy):
            result = build_metrics(cls().execute(plan))
            self.assertTrue(result.success)
            rec = next(i.record for i in result.accounting
                       if i.record.call_id == "R1")
            self.assertFalse(rec.late)


if __name__ == "__main__":
    unittest.main()
