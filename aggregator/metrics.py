"""指标层：把策略执行产物换算成完成率与白跑配额。

核心口径（对同一条轨迹的两种策略各算一遍，保证可比）：

完成率
- 必需完成率：所有必需上游都在 deadline 内成功的请求占比；
- 可选完整率：在请求成功的前提下，全部可选上游也按时成功的占比。

白跑的上游工作（已扣配额但没有换来被采用的数据）
- late_success ：deadline 后才成功，数据过期；
- late_error   ：deadline 后才报错，连错误信息都失去决策价值；
- dead_error   ：deadline 内报错；
- after_death  ：请求已确定失败后才完成（典型：拒收取消的调用跑完）；
- canceled_rejected：取消被上游拒收，调用完成时请求已收尾。
接受取消的调用不扣配额，属于“避免的白跑”，单列统计。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

from .strategy import StrategyOutcome
from .trace import RequestPlan
from .upstream import CallRecord, CallStatus

WASTE_REASONS = (
    "dead_error",
    "late_success",
    "late_error",
    "after_death",
    "canceled_rejected",
)


@dataclass
class RecordAccounting:
    record: CallRecord
    used: bool
    wasted: bool
    waste_reason: str = ""


@dataclass
class RequestResult:
    plan: RequestPlan
    strategy: str
    success: bool
    finalized_at: float
    accounting: List[RecordAccounting]
    timeline: List[dict]
    total_quota: float
    used_quota: float
    wasted_quota: float
    saved_quota: float                      # 取消被接受而回收的配额
    waste_by_reason: Dict[str, float]
    optional_received: int
    optional_total: int

    @property
    def waste_ratio(self) -> float:
        return self.wasted_quota / self.total_quota if self.total_quota else 0.0


@dataclass
class BatchMetrics:
    strategy: str
    requests: int
    successes: int
    optional_complete: int                 # 成功且可选数据全齐的请求数
    total_quota: float
    used_quota: float
    wasted_quota: float
    saved_quota: float
    waste_by_reason: Dict[str, float] = field(default_factory=dict)
    early_finalized: int = 0
    retries_launched: int = 0

    @property
    def completion_rate(self) -> float:
        return self.successes / self.requests if self.requests else 0.0

    @property
    def optional_full_rate(self) -> float:
        return self.optional_complete / self.requests if self.requests else 0.0

    @property
    def waste_ratio(self) -> float:
        return self.wasted_quota / self.total_quota if self.total_quota else 0.0

    @property
    def mean_wasted_per_request(self) -> float:
        return self.wasted_quota / self.requests if self.requests else 0.0


def build_metrics(outcome: StrategyOutcome) -> RequestResult:
    """对单次执行做逐调用的配额核算。"""
    plan = outcome.plan
    accounting: List[RecordAccounting] = []
    total = used = wasted = saved = 0.0
    by_reason: Dict[str, float] = {r: 0.0 for r in WASTE_REASONS}
    optional_set = set(plan.optional)
    optional_ok = {
        rec.upstream for rec in outcome.records
        if rec.succeeded and not rec.late and rec.upstream in optional_set
    }

    for rec in outcome.records:
        total += rec.quota_charged
        item = RecordAccounting(record=rec, used=False, wasted=False)

        if rec.status == CallStatus.CANCELED:
            saved += rec.quota_cost  # 实际未扣费，按“面值”统计被回收的配额
        elif rec.call_id in outcome.used_call_ids:
            item.used = True
            used += rec.quota_charged
        else:
            # 所有扣费但未被采用的调用都是白跑，细分原因
            item.wasted = True
            reason = _classify_waste(rec, outcome)
            item.waste_reason = reason
            wasted += rec.quota_charged
            by_reason[reason] += rec.quota_charged

        accounting.append(item)

    return RequestResult(
        plan=plan,
        strategy=outcome.strategy,
        success=outcome.success,
        finalized_at=outcome.finalized_at,
        accounting=accounting,
        timeline=outcome.timeline,
        total_quota=total,
        used_quota=used,
        wasted_quota=wasted,
        saved_quota=saved,
        waste_by_reason=by_reason,
        optional_received=len(optional_ok),
        optional_total=len(optional_set),
    )


def _classify_waste(rec: CallRecord, outcome: StrategyOutcome) -> str:
    # 优先级：“过期”是数据视角的硬事实，优先于取消过程的语义
    if rec.late and rec.succeeded:
        return "late_success"
    if rec.late:
        return "late_error"
    # 按时限内完成但未被采用
    if rec.rejected_cancel_at is not None:
        return "canceled_rejected"
    if rec.status == CallStatus.ERROR:
        return "dead_error"
    # 按时成功却未被采用：请求整体失败，数据随请求一起陪葬
    return "after_death"


def summarize(results: List[RequestResult], strategy: str) -> BatchMetrics:
    """把一批请求结果聚合成对比指标。"""
    total = sum(r.total_quota for r in results)
    used = sum(r.used_quota for r in results)
    wasted = sum(r.wasted_quota for r in results)
    saved = sum(r.saved_quota for r in results)
    by_reason = {r: 0.0 for r in WASTE_REASONS}
    for r in results:
        for k, v in r.waste_by_reason.items():
            by_reason[k] += v

    successes = sum(1 for r in results if r.success)
    optional_full = sum(
        1 for r in results
        if r.success and r.optional_received == r.optional_total
    )
    early = sum(1 for r in results if r.finalized_at < r.plan.deadline - 1e-12)
    retries = sum(
        1 for r in results for a in r.accounting if a.record.attempt > 0
    )

    return BatchMetrics(
        strategy=strategy,
        requests=len(results),
        successes=successes,
        optional_complete=optional_full,
        total_quota=total,
        used_quota=used,
        wasted_quota=wasted,
        saved_quota=saved,
        waste_by_reason=by_reason,
        early_finalized=early,
        retries_launched=retries,
    )


def simulate(strategy_cls, plans: List[RequestPlan]) -> List[RequestResult]:
    """用同一策略依次重放整组轨迹。"""
    out: List[RequestResult] = []
    for plan in plans:
        outcome = strategy_cls().execute(plan)
        out.append(build_metrics(outcome))
    return out
