"""Bounded, content-free measurements for dispatched API turns."""

from collections import Counter, deque
from dataclasses import dataclass
from statistics import median

# Codes come only from the local continuation matchers. Never format a remote
# exception, history field, user-provided label or handle into diagnostics.
MISS_LABELS = {
    "no_contract": "缺少续聊条件",
    "no_candidate": "没有可续接的记录",
    "no_results": "尚无工具结果",
    "has_photos": "含图片",
    "expired": "记录已过期",
    "prefix_mismatch": "历史前缀变化",
    "offset_too_short": "历史长度不足",
    "reply_digest_mismatch": "上轮回复不匹配",
    "tail_shape_mismatch": "新增消息不匹配",
    "no_byte_savings": "增量没有节省字节",
    "scope_mismatch:model": "模型变化",
    "scope_mismatch:effort": "推理等级变化",
    "scope_mismatch:policy": "策略变化",
    "scope_mismatch:lane_gen": "通道或绑定变化",
    "contract_mismatch:catalog": "工具目录变化",
    "contract_mismatch:format": "输出格式变化",
    "contract_mismatch:session_id": "会话变化",
}


@dataclass(frozen=True)
class DispatchSample:
    number: int
    lane: str
    resume: str
    reason: str
    full: int
    context: int
    outbound: int


class DispatchMetrics:
    """One in-memory sample per dispatch, before Worker I/O. Sizes exclude photos."""

    def __init__(self):
        self.samples = deque(maxlen=50)

    def record(self, call, lane, full, context, outbound):
        status = getattr(call, "resume_status", None)
        reason = ""
        if status == "miss":
            reason = MISS_LABELS.get(getattr(call, "resume_miss_reason", None), "其他")
        context_bytes = len(context.encode("utf-8"))
        self.samples.append(
            DispatchSample(
                getattr(call, "native_number", 0),
                lane,
                status if status in ("hit", "miss") else "none",
                reason,
                context_bytes if full is context else len(full.encode("utf-8")),
                context_bytes,
                context_bytes if outbound is context else len(outbound.encode("utf-8")),
            )
        )

    def summary(self):
        if not self.samples:
            return "本次运行暂无派发记录。"
        eligible = [s for s in self.samples if s.resume != "none"]
        hits = sum(s.resume == "hit" for s in eligible)
        misses = Counter(s.reason for s in eligible if s.reason)
        full = sum(s.full for s in self.samples)
        context = sum(s.context for s in self.samples)
        sent = sum(s.outbound for s in self.samples)
        lines = [
            (
                f"本次运行最近 {len(self.samples)} 次派发，完整上下文 {full:,} → 实发上下文 {context:,} 字节，"
                f"含路由文本 {sent:,} 字节（不含图片）。"
            )
        ]
        if eligible:
            change = f"节省 {full - context:,}" if full >= context else f"增加 {context - full:,}"
            lines.append(
                f"原生续聊命中率 {hits / len(eligible):.1%}（{hits}/{len(eligible)}），"
                f"{change} 字节。"
            )
        if misses:
            lines.append(
                "未命中原因  " + "，".join(f"{reason} {count}" for reason, count in misses.most_common())
            )
        return "\n".join(lines)

    def details(self):
        if not self.samples:
            return ""
        lines = ["本次运行的派发明细（最新在前，UTF-8 字节）"]
        for s in reversed(self.samples):
            label = {"hit": "命中", "miss": s.reason, "none": "不适用"}[s.resume]
            lines.append(
                f"任务 {s.number} · {s.lane} · 续聊 {label} · 上下文 {s.full:,} → {s.context:,} · 含路由 {s.outbound:,}"
            )
        return "\n".join(lines)


def timing_lines(rows):
    """Only count observed milestones. Missing historical samples are not zeroes."""
    successful = [events for _, stage, events in rows if stage == "completed"]
    lines = [
        (
            f"最近 {len(rows)} 次派发，成功 {len(successful)}，"
            f"取消 {sum(stage == 'cancelled' for _, stage, _ in rows)}，"
            f"失败 {sum(stage == 'failed' for _, stage, _ in rows)}。"
        )
    ]
    for label, start, end in (
        ("请求接收", "request", "received"),
        ("校验与入队", "received", "queued"),
        ("排队", "queued", "reserved"),
        ("准备与审批", "reserved", "dispatch_intent"),
        ("通知确认", "dispatch_intent", "notified"),
        ("通知至取件", "notified", "taken"),
        ("取件至首段回复", "taken", "first_reply"),
        ("首段至完整回复", "first_reply", "receipt"),
        ("接收至首段回复", "request", "first_reply"),
        ("接收至完整回复", "request", "receipt"),
        ("接收至首段写出", "request", "first_write"),
        ("完成至写出", "completed", "client_write"),
        ("写出至客户端接收确认", "client_write", "client_received"),
        ("全链路至客户端接收确认", "request", "client_received"),
        ("派发至发送确认", "dispatch_intent", "sent"),
        ("发送至接单", "sent", "taken"),
        ("接单至回执", "taken", "receipt"),
        ("回执至完成", "receipt", "completed"),
        ("接单至完成", "taken", "completed"),
        ("完成至确认已读", "completed", "released"),
        ("总耗时", "created", "completed"),
    ):
        values = []
        for e in successful:
            begin = e.get(start, e.get("created") if start == "queued" else None)
            if begin is not None and end in e and e[end] >= begin:
                values.append(e[end] - begin)
        if values:
            values.sort()
            p95 = values[(len(values) * 95 - 1) // 100]
            scale, unit = (1000, "毫秒") if p95 < 1 else (1, "秒")
            lines.append(f"{label}（{len(values)} 次成功样本）P50 {median(values)*scale:.2f} {unit}，P95 {p95*scale:.2f} {unit}")
    if not any("client_received" in e for e in successful):
        lines.append("客户端接收确认暂无样本，需客户端读完后回报。")
    resumes = [stage for _, stage, e in rows if "child_resume" in e]
    lines.append(f"子助手续接成功 {resumes.count('completed')}/{len(resumes)}")
    for label, mark, observed in (
        ("取件超时率", "pickup_timeout", {"taken", "receipt", "pickup_timeout"}),
        ("无效回执率", "invalid_receipt", {"receipt"}),
    ):
        events = [e for _, _, e in rows if observed.intersection(e)]
        count = sum(mark in e for e in events)
        if events:
            lines.append(f"{label} {count / len(events):.1%}（{count}/{len(events)}）")
    return lines
