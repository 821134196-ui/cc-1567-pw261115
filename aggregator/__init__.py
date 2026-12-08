"""服务聚合中间件：固定期限 vs 按返回情况重新分配的离散事件仿真。

模块划分：
- engine:    虚拟时钟与离散事件引擎（确定性调度，无墙钟依赖）
- upstream:  上游调用生命周期、取消语义（接受 / 拒收）与配额计费
- trace:     延迟轨迹（手工场景 + 可复现随机生成）
- strategy:  两种聚合策略：固定期限、自适应重分配
- metrics:   完成率、白跑配额等指标的计算与汇总
- report:    对比表格与时间线渲染
"""

from .engine import EventEngine
from .upstream import CallRecord, CallStatus, UpstreamRuntime
from .trace import TraceEvent, RequestPlan, TraceGenerator, UpstreamSpec
from .strategy import FixedDeadlineStrategy, AdaptiveReallocationStrategy
from .metrics import RequestResult, BatchMetrics, simulate, build_metrics
from .report import render_comparison, render_timeline

__all__ = [
    "EventEngine",
    "CallRecord",
    "CallStatus",
    "UpstreamRuntime",
    "TraceEvent",
    "RequestPlan",
    "TraceGenerator",
    "UpstreamSpec",
    "FixedDeadlineStrategy",
    "AdaptiveReallocationStrategy",
    "RequestResult",
    "BatchMetrics",
    "simulate",
    "build_metrics",
    "render_comparison",
    "render_timeline",
]
