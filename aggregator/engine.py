"""离散事件引擎：用虚拟时钟确定性地重放同一组延迟轨迹。

引擎只负责两件事：
1. 按到期时间维护事件堆，推进虚拟时间；
2. 到期回调返回新事件列表（含到期时间），由引擎统一入堆。

引擎不内置任何业务语义——取消是否被接受、配额是否消耗都由
``upstream.UpstreamRuntime`` 决定，策略代码通过 ``schedule`` 注册定时器。
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

# 事件回调签名：返回零个或多个 ScheduledEvent
Callback = Callable[["ScheduledEvent"], List["ScheduledEvent"]]


@dataclass(order=True)
class ScheduledEvent:
    """堆中存放的一次性定时事件。"""

    time: float
    tie_break: int
    seq: int
    callback: Callback = field(compare=False)
    payload: Any = field(default=None, compare=False)
    cancelled: bool = field(default=False, compare=False)


class EventEngine:
    """最小堆驱动的虚拟时钟事件引擎。

    同一时间戳的事件先按 ``tie_break``、再按注册顺序（seq）触发，保证两种
    策略在同一条轨迹上观察到完全一致的事件次序，便于公平对比。
    """

    def __init__(self) -> None:
        self._heap: List[ScheduledEvent] = []
        self._seq = 0
        self.now: float = 0.0

    def schedule(
        self, time: float, callback: Callback, payload: Any = None,
        tie_break: int = 0,
    ) -> ScheduledEvent:
        """注册一个在虚拟时间 ``time`` 触发的事件。

        ``tie_break`` 用于同一时间戳的次序控制：默认 0，取正值则排在同刻
        普通事件之后（如 deadline 收尾必须等同刻的成功回调先落地）。
        """
        if time < self.now - 1e-12:
            raise ValueError(
                f"不能把事件调度到过去：now={self.now}, requested={time}"
            )
        event = ScheduledEvent(
            time=float(time), tie_break=tie_break, seq=self._seq,
            callback=callback, payload=payload,
        )
        self._seq += 1
        heapq.heappush(self._heap, event)
        return event

    def run(self, horizon: Optional[float] = None) -> None:
        """推进引擎直到堆为空，或到达 ``horizon``。

        取消通过事件对象上的 ``cancelled`` 标记实现：回调看到标记后直接返回，
        无需从堆中删除（延迟事件本就无法物理撤回——这也正是“上游拒收取消”
        语义的建模基础）。
        """
        while self._heap:
            event = heapq.heappop(self._heap)
            if event.cancelled:
                continue
            if horizon is not None and event.time > horizon + 1e-12:
                # 超出观测窗口：重新放回并停止，窗口内事件已全部处理
                heapq.heappush(self._heap, event)
                break
            self.now = event.time
            new_events = event.callback(event) or []
            for ev in new_events:
                heapq.heappush(self._heap, ev)

    def pending(self) -> List[ScheduledEvent]:
        """当前仍在堆中的事件（调试 / 测试用）。"""
        return sorted(self._heap)
