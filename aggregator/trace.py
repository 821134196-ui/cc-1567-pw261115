"""延迟轨迹：一次聚合请求中每个上游尝试的确定性事件序列。

同一条 ``RequestPlan`` 会被两种策略各重放一次，这是对比公平性的根基——
两种策略面对的延迟、报错、取消语义完全相同，区别只在“拿到部分结果后如何
重新分配剩余时间与配额”。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class TraceEvent:
    """单次上游尝试的轨迹：发起后经过 ``latency`` 时间单位发生的事。"""

    call_id: str
    upstream: str
    latency: float
    kind: str = "success"          # success | error
    message: Optional[str] = None
    attempt: int = 0               # 0 = 主尝试，>=1 = 重试
    honors_cancel: bool = True
    quota_cost: float = 1.0

    def with_attempt(self, attempt: int) -> "TraceEvent":
        ev = TraceEvent(
            call_id=f"{self.upstream}#r{attempt}",
            upstream=self.upstream,
            latency=self.latency,
            kind=self.kind,
            message=self.message,
            attempt=attempt,
            honors_cancel=self.honors_cancel,
            quota_cost=self.quota_cost,
        )
        return ev


@dataclass
class RequestPlan:
    """一次聚合请求：必需 / 可选上游列表，加上完整轨迹。"""

    request_id: int
    deadline: float
    required: List[str]
    optional: List[str]
    specs: Dict[str, dict]                      # upstream -> 静态属性
    traces: Dict[str, TraceEvent] = field(default_factory=dict)
    backups: Dict[str, List[TraceEvent]] = field(default_factory=dict)
    description: str = ""

    def is_required(self, upstream: str) -> bool:
        return upstream in self.required


@dataclass
class UpstreamSpec:
    """生成轨迹时使用的上游静态画像。"""

    name: str
    required: bool
    median_latency: float          # 中位数延迟
    scatter: float                # 对数正态散布（sigma）
    error_rate: float
    quota_cost: float = 1.0
    honors_cancel: bool = True
    latency_hint: Optional[float] = None  # 绝对完成时刻预测（SLA / 历史 p99 ETA）


class TraceGenerator:
    """可复现的轨迹生成器（固定种子 -> 同一批轨迹）。

    延迟用截断对数正态建模：中位数为 ``median_latency``，天然右偏、恒为正，
    贴近真实上游的长尾延迟。
    """

    def __init__(self, specs: List[UpstreamSpec], deadline: float,
                 seed: int = 20261208) -> None:
        self.specs = {s.name: s for s in specs}
        self.deadline = deadline
        self._rng = random.Random(seed)

    def generate(
        self,
        request_id: int,
        backup_count: int = 1,
        description: str = "",
    ) -> RequestPlan:
        traces: Dict[str, TraceEvent] = {}
        backups: Dict[str, List[TraceEvent]] = {}
        required: List[str] = []
        optional: List[str] = []

        for spec in self.specs.values():
            traces[spec.name] = self._sample_event(spec, spec.name, attempt=0)
            if spec.required:
                required.append(spec.name)
                # 每个必需上游预置若干条“备用尝试”轨迹；是否启动由策略决定
                backups[spec.name] = [
                    self._sample_event(spec, spec.name, attempt=i + 1)
                    for i in range(backup_count)
                ]
            else:
                optional.append(spec.name)

        return RequestPlan(
            request_id=request_id,
            deadline=self.deadline,
            required=required,
            optional=optional,
            specs={
                n: {**vars(s),
                    # latency_hint 的语义是“绝对完成时刻预测”；未显式给值时
                    # 用对数正态的 p95 分位数（自 t=0 起算）作为默认 SLA
                    "latency_hint": s.latency_hint
                    if s.latency_hint is not None
                    else s.median_latency * math.exp(1.645 * s.scatter)}
                for n, s in self.specs.items()
            },
            traces=traces,
            backups=backups,
            description=description,
        )

    def _sample_event(self, spec: UpstreamSpec, name: str,
                      attempt: int) -> TraceEvent:
        latency = self._sample_latency(spec)
        kind = "error" if self._rng.random() < spec.error_rate else "success"
        return TraceEvent(
            call_id=name if attempt == 0 else f"{name}#r{attempt}",
            upstream=name,
            latency=round(latency, 3),
            kind=kind,
            message="upstream 5xx" if kind == "error" else None,
            attempt=attempt,
            honors_cancel=spec.honors_cancel,
            quota_cost=spec.quota_cost,
        )

    def _sample_latency(self, spec: UpstreamSpec) -> float:
        # lognormal：中位数 = exp(mu)，故 mu = ln(median)
        raw = math.exp(math.log(spec.median_latency)
                       + self._rng.gauss(0.0, spec.scatter))
        # 限制极端长尾，避免数值爆炸
        return max(1.0, min(raw, self.deadline * 3.0))


def make_manual_plan(
    request_id: int,
    deadline: float,
    events: List[TraceEvent],
    required: List[str],
    optional: List[str],
    backups: Optional[Dict[str, List[TraceEvent]]] = None,
    latency_hints: Optional[Dict[str, float]] = None,
    description: str = "",
) -> RequestPlan:
    """用手工指定的轨迹构造计划（三个验证场景使用）。"""
    latency_hints = latency_hints or {}
    specs: Dict[str, dict] = {}
    traces: Dict[str, TraceEvent] = {}
    for ev in events:
        traces[ev.call_id] = ev
        specs[ev.upstream] = {
            "name": ev.upstream,
            "required": ev.upstream in required,
            "honors_cancel": ev.honors_cancel,
            "quota_cost": ev.quota_cost,
            "latency_hint": latency_hints.get(ev.upstream),
        }
    return RequestPlan(
        request_id=request_id,
        deadline=deadline,
        required=list(required),
        optional=list(optional),
        specs=specs,
        traces=traces,
        backups=backups or {},
        description=description,
    )
