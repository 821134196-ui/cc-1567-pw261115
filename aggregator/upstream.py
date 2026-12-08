"""上游调用的运行时模型：生命周期、取消语义与配额计费。

计费规则（题目中的“有些调用取消后仍消耗配额”）：
- 正常完成（成功或报错）：全额扣除 ``quota_cost``，与是否已过 deadline 无关；
- 取消被上游接受：调用立即终止，**不扣配额**（未提交的工作被回收）；
- 上游拒收取消：取消请求被拒绝，调用继续跑到原始完成时刻，届时**全额扣配额**。

因此“白跑的上游工作”在指标层有两种来源：
1. 取消被拒收 / 已超 deadline 才完成的调用——配额照扣但结果用不上；
2. 请求整体失败时，所有已扣配额都没有换来成功响应。
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .engine import EventEngine, ScheduledEvent
from .trace import TraceEvent


class CallStatus(str, enum.Enum):
    PENDING = "pending"                       # 在途
    SUCCESS = "success"                       # 正常成功
    ERROR = "error"                           # 上游报错（仍全额计费）
    CANCELED = "canceled"                     # 取消被接受，未计费
    CANCELLATION_REJECTED = "cancel_rejected"  # 拒收取消，调用继续在途


@dataclass
class CallRecord:
    """一次上游调用（含重试尝试）的完整生命周期记录。"""

    call_id: str
    upstream: str
    attempt: int
    required: bool
    honors_cancel: bool
    quota_cost: float
    launched_at: float
    finish_time: Optional[float] = None
    status: CallStatus = CallStatus.PENDING
    quota_charged: float = 0.0
    late: bool = False                       # 完成时刻晚于聚合 deadline
    rejected_cancel_at: Optional[float] = None
    error_message: Optional[str] = None
    _completion_event: Optional[ScheduledEvent] = field(default=None, repr=False)

    @property
    def in_flight(self) -> bool:
        return self.status in (CallStatus.PENDING, CallStatus.CANCELLATION_REJECTED)

    @property
    def succeeded(self) -> bool:
        return self.status == CallStatus.SUCCESS


class UpstreamRuntime:
    """基于事件引擎的上游调用执行器。

    ``listener`` 需实现 ``on_call_update(record)``，每次状态转移都会通知，
    策略据此做重分配决策。
    """

    def __init__(
        self,
        engine: EventEngine,
        deadline: float,
        timeline: List[Dict[str, Any]],
        listener: Callable[[CallRecord], None],
    ) -> None:
        self.engine = engine
        self.deadline = deadline
        self.timeline = timeline
        self.listener = listener
        self.records: Dict[str, CallRecord] = {}
        self.order: List[CallRecord] = []

    # ------------------------------------------------------------------ 启动
    def launch(self, event: TraceEvent, required: bool) -> CallRecord:
        """按轨迹事件发起一次上游调用。"""
        if event.call_id in self.records:
            raise ValueError(f"调用 {event.call_id} 已存在，轨迹 call_id 必须唯一")
        rec = CallRecord(
            call_id=event.call_id,
            upstream=event.upstream,
            attempt=event.attempt,
            required=required,
            honors_cancel=event.honors_cancel,
            quota_cost=event.quota_cost,
            launched_at=self.engine.now,
        )
        completion = self.engine.schedule(
            self.engine.now + event.latency, self._make_completion(rec, event)
        )
        rec._completion_event = completion
        self.records[rec.call_id] = rec
        self.order.append(rec)
        self._log("launch", rec, f"required={required} cost={rec.quota_cost:g} "
                                  f"honors_cancel={rec.honors_cancel}")
        return rec

    # ------------------------------------------------------------------ 取消
    def request_cancel(self, rec: CallRecord, reason: str) -> None:
        """对在途调用发起取消；是否生效取决于上游是否接受取消。"""
        if not rec.in_flight or rec.rejected_cancel_at is not None:
            return
        if not rec.honors_cancel:
            # 拒收：完成事件保留在堆里，调用继续消耗配额
            rec.status = CallStatus.CANCELLATION_REJECTED
            rec.rejected_cancel_at = self.engine.now
            self._log("cancel_rejected", rec, reason)
            self.listener(rec)
            return
        # 接受：撤掉完成事件，稍后结算为 canceled。微延迟仅用于保证同刻
        # 事件的因果次序（决策日志先于取消结果），显示层按整数时间呈现
        assert rec._completion_event is not None
        rec._completion_event.cancelled = True
        self.engine.schedule(
            self.engine.now + 1e-9, self._make_cancel_accept(rec, reason)
        )

    def in_flight_records(self) -> List[CallRecord]:
        return [r for r in self.order if r.in_flight]

    # ------------------------------------------------------------- 内部回调
    def _make_completion(self, rec: CallRecord, event: TraceEvent):
        def _on_complete(_evt: ScheduledEvent):
            now = self.engine.now
            rec.finish_time = now
            rec.late = now > self.deadline + 1e-12
            if event.kind == "error":
                rec.status = CallStatus.ERROR
                rec.error_message = event.message
            else:
                rec.status = CallStatus.SUCCESS
            rec.quota_charged = rec.quota_cost  # 完成即全额计费（报错也计费）
            tag = "late_" if rec.late else ""
            self._log(f"{tag}{rec.status.value}", rec,
                      rec.error_message or f"charged={rec.quota_charged:g}")
            self.listener(rec)
            return []
        return _on_complete

    def _make_cancel_accept(self, rec: CallRecord, reason: str):
        def _on_cancel(_evt: ScheduledEvent):
            rec.status = CallStatus.CANCELED
            rec.finish_time = self.engine.now
            rec.quota_charged = 0.0  # 接受取消：配额回收
            self._log("cancel_accepted", rec, reason)
            self.listener(rec)
            return []
        return _on_cancel

    def _log(self, action: str, rec: CallRecord, note: str = "") -> None:
        self.timeline.append({
            "time": self.engine.now,
            "action": action,
            "call_id": rec.call_id,
            "upstream": rec.upstream,
            "required": rec.required,
            "note": note,
        })
