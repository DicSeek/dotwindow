"""Content-free dispatch and timing statistics, with deterministic clocks."""

import unittest
from types import SimpleNamespace

from windowbridge.api.metrics import DispatchMetrics, timing_lines
from windowbridge.api.runtime import NativeRuntime
from windowbridge.api.scheduler import ScheduleError
from windowbridge.api.streaming import Delivery
from windowbridge.responses_api import Call


class MetricsTests(unittest.TestCase):
    def test_full_path_measures_content_and_explicit_receipt_separately(self):
        now = [3.0]
        rt = NativeRuntime(clock=lambda: now[0])
        self.addCleanup(rt.close)
        call = Call("private prompt")
        call.native_request_at, call.native_received_at = 1.0, 2.0
        rid, _ = rt.admit(call, owner="me", operation="responses", digest="d" * 64)
        now[0] = 5
        rt.get_for({"A": "g"})
        rt.dispatch(call)
        now[0] = 6
        call.native_notified = True
        rt.sent(call)
        now[0] = 7
        rt.taken(call)
        stream = Delivery(rt, "me", rid)
        stream.frame("response.created", {})
        stream.frame(None, {"choices": [{"delta": {"role": "assistant"}}]})
        self.assertIsNone(stream.first)
        call.native_first_reply_at = 8.0
        now[0] = 8.2
        stream.frame("response.output_text.delta", {"delta": "private"})
        now[0] = 10
        call.native_receipt_at = 9.0
        call.finish(200, {"status": "completed"})
        with self.assertRaisesRegex(ScheduleError, "result_not_written"):
            rt.scheduler.client_receipt("me", rid)
        now[0] = 11
        stream.finish()
        self.assertIn("客户端接收确认暂无样本", rt.scheduler.timing_summary())
        with self.assertRaisesRegex(ScheduleError, "not_found"):
            rt.scheduler.client_receipt("other", rid)
        now[0] = 12
        rt.scheduler.client_receipt("me", rid)
        now[0] = 15
        rt.scheduler.client_receipt("me", rid)
        stream.finish()
        times = rt.scheduler.recent_timings()[0][2]
        self.assertEqual([times[k] for k in (
            "request", "received", "queued", "reserved", "notified", "taken", "first_reply",
            "first_write", "receipt", "completed", "client_write", "client_received",
        )], [1, 2, 3, 5, 6, 7, 8, 8.2, 9, 10, 11, 12])
        report = rt.scheduler.timing_summary()
        self.assertIn("全链路至客户端接收确认（1 次成功样本）P50 11.00 秒", report)
        self.assertNotIn("private", report)
        self.assertNotIn(rid, report)

    def test_size_units_reasons_and_bounded_memory(self):
        stats = DispatchMetrics()
        self.assertEqual(stats.details(), "")
        for number in range(53):
            call = SimpleNamespace(native_number=number)
            if number == 51:
                call.resume_status = "hit"
            if number in (50, 52):
                call.resume_status = "miss"
                call.resume_miss_reason = "prefix_mismatch" if number == 50 else "secret label"
            data = "敏感文字"
            stats.record(call, "A", data, "文" if number == 51 else data, "more " + data)
        self.assertEqual(len(stats.samples), 50)
        self.assertEqual(stats.samples[0].number, 3)
        self.assertEqual(
            (stats.samples[-2].full, stats.samples[-2].context, stats.samples[-2].outbound), (12, 3, 17)
        )
        report = stats.summary() + stats.details() + repr(stats.samples)
        self.assertIn("命中率 33.3%（1/3）", report)
        self.assertIn("历史前缀变化 1", report)
        self.assertIn("节省 9 字节", report)
        self.assertNotIn("敏感文字", report)
        self.assertNotIn("secret label", report)

    def test_pickup_budget_is_distinct_from_user_cancellation(self):
        rt = NativeRuntime()
        self.addCleanup(rt.close)
        for mode in ("manual", "pickup", "taken"):
            call = Call("fixture")
            rt.admit(call, owner="me", operation="responses", digest="b" * 64)
            rt.get_for({"A": "g"})
            rt.dispatch(call)
            rt.sent(call)
            if mode == "taken":
                rt.taken(call)
                call.finish(200, {"status": "completed"})
                rt.acknowledge(call)
            else:
                rt.cancel_active(call, pickup_timeout=mode == "pickup")
                rt.confirm_cancel("A", "g", call.native_lease.mid)
        summary = rt.scheduler.timing_summary()
        self.assertIn("取件超时率 50.0%（1/2）", summary)
        self.assertNotIn("无效回执率", summary)

    def test_phase_percentiles_omit_missing_and_negative_intervals(self):
        rows = [("A", "completed", {"created": 0, "reserved": t, "completed": 100}) for t in range(1, 21)]
        rows.extend([("A", "completed", {"created": 11, "reserved": 0}), ("A", "failed", {})])
        report = "\n".join(timing_lines(rows))
        self.assertIn("排队（20 次成功样本）P50 10.50 秒，P95 19.00 秒", report)
        self.assertNotIn("接单至回执", report)
        self.assertNotIn("取件超时率", report)
