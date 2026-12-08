#!/usr/bin/env python3
"""演示入口：三个验证场景的完整时间线 + 同组轨迹的批量对比。

运行：python3 -m aggregator.demo
"""

from __future__ import annotations

from .metrics import build_metrics, simulate, summarize
from .report import render_comparison, render_timeline
from .scenarios import batch_suite, manual_scenarios
from .strategy import AdaptiveReallocationStrategy, FixedDeadlineStrategy


def main() -> None:
    # ------------------------------------------------------------ 手工场景
    for plan in manual_scenarios():
        fixed = build_metrics(FixedDeadlineStrategy().execute(plan))
        adaptive = build_metrics(AdaptiveReallocationStrategy().execute(plan))
        print(render_timeline(fixed))
        print(render_timeline(adaptive))
        print()

    # ------------------------------------------------------------ 批量对比
    plans = batch_suite(count=300)
    fixed_results = simulate(FixedDeadlineStrategy, plans)
    adaptive_results = simulate(AdaptiveReallocationStrategy, plans)

    # 公平性自检：两种策略对每个主尝试观察到的发起/完成时刻必须一致
    _assert_fair_replay(fixed_results, adaptive_results)

    fixed_metrics = summarize(fixed_results, FixedDeadlineStrategy.name)
    adaptive_metrics = summarize(adaptive_results,
                                 AdaptiveReallocationStrategy.name)
    print(render_comparison(fixed_metrics, adaptive_metrics))


def _assert_fair_replay(fixed_results, adaptive_results) -> None:
    """两种策略必须重放同一组轨迹：主尝试的发起时刻与预定完成时刻一致。

    实际完成时刻允许不同——自适应策略可能提前取消调用；但轨迹本身
    （发起时刻 + 延迟 = 预定完成时刻）必须逐调用相等，否则对比不公平。
    """
    for fr, ar in zip(fixed_results, adaptive_results):
        f_primary = {i.record.call_id: i.record for i in fr.accounting
                     if i.record.attempt == 0}
        a_primary = {i.record.call_id: i.record for i in ar.accounting
                     if i.record.attempt == 0}
        assert f_primary.keys() == a_primary.keys()
        for call_id, f_rec in f_primary.items():
            a_rec = a_primary[call_id]
            assert f_rec.launched_at == a_rec.launched_at
            trace = fr.plan.traces[f_rec.upstream]
            scheduled_finish = f_rec.launched_at + trace.latency
            assert a_rec.launched_at + trace.latency == scheduled_finish


if __name__ == "__main__":
    main()
