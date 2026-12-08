"""验证场景定义。

三个手工场景对应用户要求的三类验证，轨迹中的每一个时间点都是显式指定的，
因此断言可以精确到“谁在什么时刻做了什么”：

1. required_last        —— 必需数据最后返回（恰好在 deadline 前）
2. stale_optional_late  —— 过期可选数据在 deadline 之后才迟到
3. upstream_rejects     —— 上游拒收取消，配额照扣

另有一个固定种子生成的批量套件，用于统计完成率与白跑配额。
"""

from __future__ import annotations

from typing import List

from .trace import (
    RequestPlan,
    TraceEvent,
    TraceGenerator,
    UpstreamSpec,
    make_manual_plan,
)

DEADLINE = 100.0


def ev(call_id: str, latency: float, *, kind: str = "success",
       message: str = None, honors_cancel: bool = True,
       quota_cost: float = 1.0) -> TraceEvent:
    upstream = call_id.split("#")[0]
    return TraceEvent(
        call_id=call_id,
        upstream=upstream,
        latency=latency,
        kind=kind,
        message=message,
        honors_cancel=honors_cancel,
        quota_cost=quota_cost,
    )


# ---------------------------------------------------------------- 场景 1
def scenario_required_last() -> RequestPlan:
    """必需数据 R2 最后返回（t=97），自适应策略必须等到它，不能提前误杀。"""
    events = [
        ev("R1", 30),
        ev("R2", 97),                       # 最后一个返回的必需数据
        ev("O1", 25),
        ev("O2", 55, honors_cancel=False),  # 拒收取消，配额无法回收
    ]
    return make_manual_plan(
        request_id=1,
        deadline=DEADLINE,
        events=events,
        required=["R1", "R2"],
        optional=["O1", "O2"],
        description="场景1：必需数据 R2 最后返回（t=97，deadline=100）",
    )


# ---------------------------------------------------------------- 场景 2
def scenario_stale_optional_late() -> RequestPlan:
    """可选数据 O2 在 deadline 之后才成功：固定策略白跑，自适应应提前取消。"""
    events = [
        ev("R1", 30),
        ev("R2", 45),
        ev("O1", 20),
        ev("O2", 130, honors_cancel=False),  # 迟到且拒收取消 -> 过期白跑
        ev("O3", 80, honors_cancel=True),    # 准时；预测会迟到，自适应提前取消
    ]
    return make_manual_plan(
        request_id=2,
        deadline=DEADLINE,
        events=events,
        required=["R1", "R2"],
        optional=["O1", "O2", "O3"],
        # latency_hint 是绝对完成时刻预测，在必需齐备（t=45）后才被消费：
        # O2 预测 ETA=125 注定过期；O3 预测 ETA=115 同样过期，
        # 但 O3 实际 t=80 准时完成——预测型取消会损失部分本可到达的数据，
        # 这是该策略的固有代价，时间线会如实展示
        latency_hints={"O2": 125.0, "O3": 115.0},
        description="场景2：可选数据 O2 迟到至 t=130（deadline=100，数据过期）",
    )


# ---------------------------------------------------------------- 场景 3
def scenario_upstream_rejects_cancel() -> RequestPlan:
    """必需上游报错导致请求失败；O2 拒收取消，取消后仍跑完并消耗配额。"""
    events = [
        ev("R1", 30),
        ev("R2", 40, kind="error", message="upstream 5xx"),
        ev("O1", 25),
        ev("O2", 70, honors_cancel=False, quota_cost=2.0),  # 拒收取消
    ]
    # R2 预置一次备用尝试，但延迟 70：在 t=40 时剩余期限 60，注定过期
    backup = ev("R2#r1", 70, kind="success")
    return make_manual_plan(
        request_id=3,
        deadline=DEADLINE,
        events=events,
        required=["R1", "R2"],
        optional=["O1", "O2"],
        backups={"R2": [backup]},
        description="场景3：R2 报错且备用尝试注定过期；O2 拒收取消仍扣配额",
    )


def manual_scenarios() -> List[RequestPlan]:
    return [
        scenario_required_last(),
        scenario_stale_optional_late(),
        scenario_upstream_rejects_cancel(),
    ]


# ---------------------------------------------------------------- 批量套件
def batch_suite(count: int = 300, seed: int = 20261208) -> List[RequestPlan]:
    """固定种子生成的同一组轨迹，两种策略各重放一次。"""
    specs = [
        UpstreamSpec("R1", required=True, median_latency=40, scatter=0.35,
                     error_rate=0.08, quota_cost=1.0),
        UpstreamSpec("R2", required=True, median_latency=55, scatter=0.45,
                     error_rate=0.10, quota_cost=1.0),
        UpstreamSpec("O1", required=False, median_latency=35, scatter=0.4,
                     error_rate=0.05, quota_cost=1.0),
        UpstreamSpec("O2", required=False, median_latency=60, scatter=0.6,
                     error_rate=0.05, quota_cost=2.0, honors_cancel=False),
        UpstreamSpec("O3", required=False, median_latency=75, scatter=0.7,
                     error_rate=0.05, quota_cost=1.0),
    ]
    gen = TraceGenerator(specs, deadline=DEADLINE, seed=seed)
    return [gen.generate(i, backup_count=1,
                         description=f"随机轨迹请求 {i}") for i in range(count)]
