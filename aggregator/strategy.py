"""两种聚合策略：固定期限分配 vs 按返回情况重新分配。

两种策略在 t=0 的初始动作完全一致（全部上游同时发起），保证同一起跑线；
差异只出现在“部分结果返回之后”：

固定期限（FixedDeadlineStrategy）
- 不做任何中途调整：必需上游报错也不重试，可选上游一直等到 deadline；
- deadline 到期统一取消所有在途调用，能接受取消的上游回收配额。

自适应重分配（AdaptiveReallocationStrategy）
- 必需上游报错且剩余期限足够容纳一次备用尝试时，立即启动重试（重分配时间预算）；
- 剩余期限不足以让备用尝试按时返回时，明确放弃重试并记录原因；
- 必需数据齐备且没有可增值的在途调用时提前收尾，不必等满 deadline；
- 必需数据确定拿不到时，立刻取消全部可选调用——它们的价值已随依赖消失。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, List, Optional, Set

from .engine import EventEngine
from .trace import RequestPlan, TraceEvent
from .upstream import CallRecord, CallStatus, UpstreamRuntime


@dataclass
class StrategyOutcome:
    """一次策略执行的原始产物，指标计算在 metrics 层完成。"""

    strategy: str
    plan: RequestPlan
    records: List[CallRecord]
    timeline: List[dict]
    used_call_ids: Set[str]
    finalized_at: float

    @property
    def success(self) -> bool:
        """必需上游全部有按时成功的调用即为成功。"""
        succeeded = {r.upstream for r in self.records
                     if r.succeeded and not r.late and r.required}
        return all(u in succeeded for u in self.plan.required)


class BaseStrategy(ABC):
    name = "base"

    def execute(self, plan: RequestPlan) -> StrategyOutcome:
        self.plan = plan
        self.deadline = plan.deadline
        self.engine = EventEngine()
        self.timeline: List[dict] = []
        self.runtime = UpstreamRuntime(
            self.engine, plan.deadline, self.timeline, self._on_update
        )
        self.finalized = False
        self.finalized_at = plan.deadline
        self.required_ok: Set[str] = set()
        self.optional_ok: Set[str] = set()

        # 统一在 deadline 时刻触发收尾检查（自适应也可能提前收尾）。
        # tie_break=1：deadline 同刻的成功/报错回调先落地，收尾只处理仍在途的
        self.engine.schedule(plan.deadline, self._on_deadline, tie_break=1)
        self._start()
        self.engine.run()  # 排空队列：拒收取消的迟到完成事件也要跑完计费

        used = self._collect_used()
        return StrategyOutcome(
            strategy=self.name,
            plan=plan,
            records=list(self.runtime.order),
            timeline=self.timeline,
            used_call_ids=used,
            finalized_at=self.finalized_at,
        )

    # -------------------------------------------------------------- 钩子
    @abstractmethod
    def _start(self) -> None: ...

    @abstractmethod
    def _handle_update(self, rec: CallRecord) -> None: ...

    # -------------------------------------------------------------- 公共
    def _on_update(self, rec: CallRecord) -> None:
        if self.finalized:
            # 收尾后的迟到结果（典型：拒收取消的调用跑完了）不再驱动决策
            return
        # 取消接受的结算回调是 request_cancel 的延续，取消决策已经在发起方
        # 完成，这里只记账、不重入重评估
        if rec.status == CallStatus.CANCELED:
            return
        if rec.succeeded and not rec.late:
            if rec.required:
                self.required_ok.add(rec.upstream)
            else:
                self.optional_ok.add(rec.upstream)
        self._handle_update(rec)

    def _on_deadline(self, _evt) -> list:
        if not self.finalized:
            self._finalize("deadline 到期，统一取消在途调用")
        return []

    def _finalize(self, reason: str) -> None:
        if self.finalized:
            return
        self.finalized = True
        self.finalized_at = self.engine.now
        self._decide("finalize", reason)
        for rec in self.runtime.in_flight_records():
            self.runtime.request_cancel(rec, reason)

    def _collect_used(self) -> Set[str]:
        if not all(u in self.required_ok for u in self.plan.required):
            return set()  # 请求失败：没有任何结果被采用
        used = set()
        for rec in self.runtime.order:
            if rec.succeeded and not rec.late:
                used.add(rec.call_id)
        return used

    def _decide(self, action: str, note: str) -> None:
        self.timeline.append({
            "time": self.engine.now,
            "action": action,
            "call_id": "-",
            "upstream": "-",
            "required": None,
            "note": note,
        })


class FixedDeadlineStrategy(BaseStrategy):
    """固定期限：期限和调用分配在 t=0 一次确定，中途不调整。"""

    name = "fixed-deadline"

    def _start(self) -> None:
        self._decide("allocate", "固定分配：全部上游同时发起，等待至 deadline")
        for upstream in [*self.plan.required, *self.plan.optional]:
            ev = self.plan.traces[upstream]
            self.runtime.launch(ev, required=upstream in self.plan.required)

    def _handle_update(self, rec: CallRecord) -> None:
        # 固定策略对任何中途事件都不反应：不重试、不提前取消
        if rec.status == CallStatus.ERROR and rec.required:
            self._decide("ignore_error",
                         f"必需上游 {rec.upstream} 报错：固定策略不重试，"
                         f"继续等待其余调用至 deadline")


class AdaptiveReallocationStrategy(BaseStrategy):
    """按返回情况重新分配时间与配额。"""

    name = "adaptive-reallocation"

    def __init__(self) -> None:
        self.backup_cursor: Dict[str, int] = {}
        self.inflight_attempt: Dict[str, str] = {}  # upstream -> 在途 call_id
        self.dead_required: Set[str] = set()        # 已确定失败的必需槽位
        self.cancel_requested: Set[str] = set()     # 已发起取消的调用（防重入）
        self._in_reevaluate = False                  # 拒收取消同步通知的重入保护

    def _start(self) -> None:
        self._decide("allocate", "初始分配：全部上游同时发起，随后按返回情况重分配")
        for upstream in [*self.plan.required, *self.plan.optional]:
            ev = self.plan.traces[upstream]
            self._launch(upstream, ev, required=upstream in self.plan.required)

    def _launch(self, upstream: str, ev: TraceEvent, required: bool) -> None:
        rec = self.runtime.launch(ev, required=required)
        if required:
            self.inflight_attempt[upstream] = rec.call_id

    def _handle_update(self, rec: CallRecord) -> None:
        # 只有终态才释放槽位；CANCELLATION_REJECTED 仍是在途，保留映射
        terminal = rec.status in (
            CallStatus.SUCCESS, CallStatus.ERROR, CallStatus.CANCELED
        )
        if rec.required and terminal:
            self.inflight_attempt.pop(rec.upstream, None)

            if rec.status == CallStatus.ERROR and rec.upstream not in self.required_ok:
                self._maybe_retry(rec.upstream)

        self._reevaluate()

    # ------------------------------------------------------ 重分配动作
    def _maybe_retry(self, upstream: str) -> None:
        backups = self.plan.backups.get(upstream, [])
        idx = self.backup_cursor.get(upstream, 0)
        if idx >= len(backups):
            self._mark_dead(upstream, "无备用尝试可用，槽位判定失败")
            return
        backup = backups[idx]
        self.backup_cursor[upstream] = idx + 1
        remaining = self.deadline - self.engine.now
        if remaining + 1e-12 < backup.latency:
            self._mark_dead(
                upstream,
                f"剩余期限 {remaining:.1f} < 备用尝试延迟 {backup.latency:.1f}，"
                f"放弃重试（避免注定过期的白跑）",
            )
            return
        self._decide(
            "reallocate_retry",
            f"必需上游 {upstream} 报错：剩余期限 {remaining:.1f} 可容纳备用尝试 "
            f"{backup.latency:.1f}，启动重试 {backup.call_id}",
        )
        self._launch(upstream, backup, required=True)

    def _mark_dead(self, upstream: str, reason: str) -> None:
        self.dead_required.add(upstream)
        self._decide("give_up", f"必需上游 {upstream} 报错：{reason}")

    def _reevaluate(self) -> None:
        if self.finalized or self._in_reevaluate:
            # 拒收取消会在 request_cancel 内同步回调本方法；外层评估尚未
            # 走完，重入只会产生重复决策，直接忽略
            return
        self._in_reevaluate = True
        try:
            self._reevaluate_locked()
        finally:
            self._in_reevaluate = False

    def _reevaluate_locked(self) -> None:
        required = set(self.plan.required)

        # 情形一：必需数据齐备——请求成功已锁定，剩余在途调用只剩边际价值。
        # 此时按延迟预测取消注定过期的可选调用，再决定能否提前收尾。
        if required <= self.required_ok:
            self._cancel_forecast_late_optional()
            if not self.runtime.in_flight_records():
                self._finalize("必需数据已齐备且无在途调用，提前收尾")
            return

        # 情形二：某个必需槽位已无药可救（报错且无在途尝试、无可行重试）
        dead_slot: Optional[str] = next(iter(self.dead_required), None)
        if dead_slot is not None:
            targets = [r for r in self.runtime.in_flight_records()
                       if not r.required and r.call_id not in self.cancel_requested]
            if targets:
                self._decide(
                    "reallocate_cancel_optional",
                    f"必需上游 {dead_slot} 确定失败：可选数据失去价值，"
                    f"立即取消 {len(targets)} 个在途可选调用",
                )
            for rec in targets:
                self._cancel(rec, f"依赖的必需上游 {dead_slot} 失败")
            if not self.runtime.in_flight_records():
                self._finalize(f"必需上游 {dead_slot} 失败，请求无法成功")
            # 仍有必需在途（其他槽位）则等它们落地后再次评估

    def _cancel_forecast_late_optional(self) -> None:
        """依据上游延迟预测，取消预计无法在 deadline 前返回的可选调用。

        只允许在必需数据齐备之后调用：请求成败未定时可选数据仍有交付价值，
        预测只能用于“成功已锁定后的边际取舍”，不能提前枪毙。latency_hint
        是对**绝对完成时刻**的预测（真实系统中即 SLA / 历史 p99 ETA），
        固定策略不消费这个信息。

        两阶段执行：先判定全部目标并登记一条决策日志，再统一发起取消，
        避免拒收取消的同步回调重入时产生重复决策日志。
        """
        targets = [
            rec for rec in self.runtime.in_flight_records()
            if not rec.required
            and rec.call_id not in self.cancel_requested
            and (self.plan.specs.get(rec.upstream, {})
                 .get("latency_hint", float("inf"))) > self.deadline + 1e-12
        ]
        if not targets:
            return
        etas = ", ".join(
            f"{r.upstream}(预计 t="
            f"{self.plan.specs[r.upstream]['latency_hint']:.0f})"
            for r in targets
        )
        self._decide(
            "reallocate_cancel_late",
            f"延迟预测显示以下可选调用注定过期，提前取消以回收配额：{etas}",
        )
        for rec in targets:
            self._cancel(rec, "预测完成时刻晚于 deadline，数据将过期")

    def _cancel(self, rec: "CallRecord", reason: str) -> None:
        self.cancel_requested.add(rec.call_id)
        self.runtime.request_cancel(rec, reason)
