"""纯文本报告渲染：策略对比表与单请求决策时间线（无第三方依赖）。"""

from __future__ import annotations

from typing import List

from .metrics import BatchMetrics, RequestResult, WASTE_REASONS

WASTE_LABELS = {
    "dead_error": "期限内报错",
    "late_success": "过期成功(数据迟到)",
    "late_error": "过期报错",
    "after_death": "失败后到达",
    "canceled_rejected": "拒收取消后完成",
}


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def render_comparison(fixed: BatchMetrics, adaptive: BatchMetrics) -> str:
    """同组轨迹下两种策略的并排对比。"""
    lines: List[str] = []
    lines.append("=" * 78)
    lines.append(f"同组延迟轨迹对比（各 {fixed.requests} 个请求，轨迹完全相同）")
    lines.append("=" * 78)

    rows = [
        ("必需数据完成率", _pct(fixed.completion_rate),
         _pct(adaptive.completion_rate)),
        ("成功且可选数据全齐占比", _pct(fixed.optional_full_rate),
         _pct(adaptive.optional_full_rate)),
        ("总消耗配额", f"{fixed.total_quota:.1f}",
         f"{adaptive.total_quota:.1f}"),
        ("有效配额（换来被采用数据）", f"{fixed.used_quota:.1f}",
         f"{adaptive.used_quota:.1f}"),
        ("白跑配额合计", f"{fixed.wasted_quota:.1f}",
         f"{adaptive.wasted_quota:.1f}"),
        ("白跑占总配额比", _pct(fixed.waste_ratio),
         _pct(adaptive.waste_ratio)),
        ("单请求平均白跑", f"{fixed.mean_wasted_per_request:.3f}",
         f"{adaptive.mean_wasted_per_request:.3f}"),
        ("取消接受而回收的配额", f"{fixed.saved_quota:.1f}",
         f"{adaptive.saved_quota:.1f}"),
        ("提前收尾请求数", str(fixed.early_finalized),
         str(adaptive.early_finalized)),
        ("启动重试次数", str(fixed.retries_launched),
         str(adaptive.retries_launched)),
    ]

    header = f"{'指标':<26}{'固定期限':>18}{'自适应重分配':>20}    差值(自适应-固定)"
    lines.append(header)
    lines.append("-" * 78)
    for label, a, b in rows:
        delta = _delta(a, b)
        lines.append(f"{label:<26}{a:>18}{b:>20}    {delta}")

    lines.append("")
    lines.append("白跑配额按原因拆分：")
    lines.append(f"  {'原因':<22}{'固定期限':>14}{'自适应重分配':>18}")
    for reason in WASTE_REASONS:
        lines.append(
            f"  {WASTE_LABELS[reason]:<20}"
            f"{fixed.waste_by_reason[reason]:>14.1f}"
            f"{adaptive.waste_by_reason[reason]:>18.1f}"
        )
    lines.append("=" * 78)
    return "\n".join(lines)


def _delta(a: str, b: str) -> str:
    try:
        fa, fb = float(a.rstrip("%")), float(b.rstrip("%"))
    except ValueError:
        return ""
    d = fb - fa
    if abs(d) < 0.05:
        return "≈ 0"
    return f"{d:+.1f}" + (" pp" if "%" in a else "")


def render_timeline(result: RequestResult) -> str:
    """渲染单请求的完整决策时间线与逐调用账单。"""
    plan = result.plan
    lines: List[str] = []
    lines.append("#" * 78)
    head = (f"请求 #{plan.request_id} [{result.strategy}] "
            f"{plan.description}")
    lines.append(head)
    lines.append(
        f"deadline={plan.deadline:g} | 必需={plan.required} 可选={plan.optional} "
        f"| 结果={'成功' if result.success else '失败'} "
        f"| 收尾时刻 t={result.finalized_at:g}"
    )
    lines.append("#" * 78)
    lines.append(f"{'t':>7}  {'事件':<22}{'调用':<12}{'必需':<6}说明")
    lines.append("-" * 78)
    # 时间线按引擎推进顺序追加；同刻事件保持追加顺序（真实因果次序）
    for entry in result.timeline:
        required = "是" if entry["required"] else ("否" if entry["required"] is False else "-")
        lines.append(
            f"{entry['time']:>7.0f}  {entry['action']:<22}"
            f"{entry['call_id']:<12}{required:<6}{entry['note']}"
        )

    lines.append("-" * 78)
    lines.append("逐调用配额账单：")
    lines.append(
        f"  {'调用':<12}{'状态':<16}{'完成时刻':>8}{'计费':>7}  {'归类'}"
    )
    for item in result.accounting:
        rec = item.record
        finish = f"{rec.finish_time:.1f}" if rec.finish_time is not None else "-"
        if item.used:
            verdict = "有效（数据被采用）"
        elif item.wasted:
            verdict = f"白跑：{WASTE_LABELS.get(item.waste_reason, item.waste_reason)}"
        else:
            verdict = "取消被接受，未计费"
        lines.append(
            f"  {rec.call_id:<12}{rec.status.value:<16}{finish:>8}"
            f"{rec.quota_charged:>7.1f}  {verdict}"
        )
    lines.append(
        f"  合计：总配额={result.total_quota:.1f} 有效={result.used_quota:.1f} "
        f"白跑={result.wasted_quota:.1f} 回收={result.saved_quota:.1f}"
    )
    lines.append("#" * 78)
    return "\n".join(lines)
