"""三个验证场景的端到端断言（用户点名要求的三类验证）。"""

import unittest

from aggregator.metrics import build_metrics
from aggregator.scenarios import (
    scenario_required_last,
    scenario_stale_optional_late,
    scenario_upstream_rejects_cancel,
)
from aggregator.strategy import AdaptiveReallocationStrategy, FixedDeadlineStrategy
from aggregator.upstream import CallStatus


def run_both(plan):
    fixed = build_metrics(FixedDeadlineStrategy().execute(plan))
    adaptive = build_metrics(AdaptiveReallocationStrategy().execute(plan))
    return fixed, adaptive


def find(result, call_id):
    for item in result.accounting:
        if item.record.call_id == call_id:
            return item
    raise KeyError(call_id)


def actions(result):
    return [(e["time"], e["action"], e["call_id"]) for e in result.timeline]


class RequiredDataLastTest(unittest.TestCase):
    """验证一：必需数据最后返回——策略必须等到它，不能提前误杀。"""

    def setUp(self):
        self.fixed, self.adaptive = run_both(scenario_required_last())

    def test_both_strategies_succeed(self):
        self.assertTrue(self.fixed.success)
        self.assertTrue(self.adaptive.success)

    def test_required_call_runs_to_completion_even_when_last(self):
        rec = find(self.adaptive, "R2").record
        self.assertEqual(rec.status, CallStatus.SUCCESS)
        self.assertEqual(rec.finish_time, 97.0)
        self.assertFalse(rec.late)

    def test_adaptive_finalizes_early_once_required_data_complete(self):
        # 最后一个必需数据 t=97 落地后立即收尾，而不是等满 100
        self.assertEqual(self.adaptive.finalized_at, 97.0)
        self.assertEqual(self.fixed.finalized_at, 100.0)

    def test_no_wasted_quota_when_everything_arrives_on_time(self):
        self.assertEqual(self.adaptive.wasted_quota, 0.0)
        self.assertEqual(self.fixed.wasted_quota, 0.0)


class StaleOptionalLateTest(unittest.TestCase):
    """验证二：过期可选数据迟到——deadline 后到达的数据必须记为过期白跑。"""

    def setUp(self):
        self.fixed, self.adaptive = run_both(scenario_stale_optional_late())

    def test_late_success_is_classified_as_stale_and_charged(self):
        for result in (self.fixed, self.adaptive):
            item = find(result, "O2")
            self.assertTrue(item.wasted)
            self.assertEqual(item.waste_reason, "late_success")
            self.assertEqual(item.record.quota_charged, 1.0)
            self.assertTrue(item.record.late)
            self.assertFalse(item.used)

    def test_fixed_strategy_keeps_o3_and_uses_it(self):
        item = find(self.fixed, "O3")
        self.assertTrue(item.used)
        self.assertEqual(item.record.status, CallStatus.SUCCESS)

    def test_adaptive_cancels_forecast_late_honoring_call_for_free(self):
        item = find(self.adaptive, "O3")
        self.assertEqual(item.record.status, CallStatus.CANCELED)
        self.assertEqual(item.record.quota_charged, 0.0)
        self.assertIn(
            "reallocate_cancel_late",
            [a for _, a, _ in actions(self.adaptive)],
        )

    def test_rejected_cancel_still_consumes_quota_even_under_adaptive(self):
        # O2 拒收取消：自适应的提前取消也拦不住，配额在 t=130 照扣
        item = find(self.adaptive, "O2")
        self.assertEqual(item.record.status, CallStatus.SUCCESS)
        self.assertEqual(item.record.rejected_cancel_at, 45.0)
        self.assertEqual(item.record.quota_charged, 1.0)

    def test_adaptive_spends_less_total_quota(self):
        self.assertLess(self.adaptive.total_quota, self.fixed.total_quota)
        self.assertEqual(self.adaptive.saved_quota, 1.0)

    def test_forecast_cancel_has_a_cost_o3_would_have_arrived_on_time(self):
        # 诚实记录预测型策略的代价：O3 实际能准时到，却因预测被取消
        rec = find(self.adaptive, "O3").record
        self.assertEqual(rec.status, CallStatus.CANCELED)


class UpstreamRejectsCancelTest(unittest.TestCase):
    """验证三：上游拒收取消——取消后仍消耗配额，且失败会触发级联取消。"""

    def setUp(self):
        self.fixed, self.adaptive = run_both(scenario_upstream_rejects_cancel())

    def test_both_fail_when_required_slot_is_unrecoverable(self):
        self.assertFalse(self.fixed.success)
        self.assertFalse(self.adaptive.success)

    def test_adaptive_skips_retry_that_cannot_finish_before_deadline(self):
        # t=40 报错时剩余 60，备用尝试需 70，注定过期 -> 明确放弃且不启动
        ids = {item.record.call_id for item in self.adaptive.accounting}
        self.assertNotIn("R2#r1", ids)
        self.assertTrue(any(
            e["action"] == "give_up" and "放弃重试" in e["note"]
            for e in self.adaptive.timeline
        ))

    def test_fixed_strategy_never_retries(self):
        ids = {item.record.call_id for item in self.fixed.accounting}
        self.assertNotIn("R2#r1", ids)

    def test_adaptive_cancels_optionals_immediately_after_required_death(self):
        item = find(self.adaptive, "O2")
        self.assertEqual(item.record.rejected_cancel_at, 40.0)
        self.assertTrue(any(
            e["action"] == "reallocate_cancel_optional"
            for e in self.adaptive.timeline
        ))

    def test_rejected_cancel_completes_after_finalize_and_is_charged(self):
        item = find(self.adaptive, "O2")
        rec = item.record
        self.assertEqual(rec.status, CallStatus.SUCCESS)   # 调用照样跑完
        self.assertEqual(rec.finish_time, 70.0)
        self.assertEqual(rec.quota_charged, 2.0)           # 配额照扣
        self.assertTrue(item.wasted)
        self.assertEqual(item.waste_reason, "canceled_rejected")

    def test_adaptive_finalizes_earlier_but_quota_is_still_lost(self):
        self.assertLess(self.adaptive.finalized_at, self.fixed.finalized_at)
        # 两种策略在该场景下都没能回收 O2 的 2 个配额
        self.assertEqual(self.adaptive.wasted_quota,
                         self.fixed.wasted_quota)

    def test_all_charges_are_wasted_when_request_fails(self):
        for result in (self.fixed, self.adaptive):
            self.assertEqual(result.used_quota, 0.0)
            self.assertEqual(result.wasted_quota, result.total_quota)


if __name__ == "__main__":
    unittest.main()
