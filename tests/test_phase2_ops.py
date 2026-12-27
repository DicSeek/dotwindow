"""Tests for Phase 2 multi-lane scheduler resilience, preflight verifier, and L2 dry-run runner.

100% offline: never touches live port 8765, never deploys to cloud, never contacts real Dot
or external APIs.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from scripts import native_l2_runner, phase2_preflight
from windowbridge.api.scheduler import (
    COOLDOWN_BASE_SECONDS,
    COOLDOWN_MAX_SECONDS,
    HEALTH_WINDOW_SECONDS,
    Scheduler,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
DIGEST = hashlib.sha256(b"phase2-ops-fixture").hexdigest()


class SchedulerMultiLaneResilienceTests(unittest.TestCase):
    def setUp(self):
        self.now = [10_000.0]
        self.sched = Scheduler(clock=lambda: self.now[0])
        self.addCleanup(self.sched.close)

    def _submit(self, owner="owner", lanes=("A", "B"), **kwargs):
        return self.sched.submit(owner, "responses", DIGEST, lanes=lanes, **kwargs)[0]

    def _complete_turn(self, live, lane, pickup_s=5.0, work_s=3.0, *, resumed=False):
        self._submit(lanes=(lane,))
        lease = self.sched.reserve(live)
        self.assertIsNotNone(lease)
        self.assertEqual(lease.lane, lane)
        self.assertTrue(self.sched.dispatch(lease, resumed=resumed))
        self.assertTrue(self.sched.sent(lease))
        self.now[0] += pickup_s
        self.assertTrue(self.sched.taken(lease))
        self.now[0] += work_s
        self.assertTrue(self.sched.finish(lease, "completed"))
        self.assertTrue(self.sched.acknowledge(lease))
        return lease

    def _unclaimed_timeout_turn(self, live, lane, wait_s=75.0):
        self._submit(lanes=(lane,))
        lease = self.sched.reserve(live)
        self.assertIsNotNone(lease)
        self.assertEqual(lease.lane, lane)
        self.assertTrue(self.sched.dispatch(lease))
        self.assertTrue(self.sched.sent(lease))
        self.now[0] += wait_s
        self.sched.cancel("owner", lease.id, local=True)
        self.assertTrue(self.sched.finish(lease, "cancelled"))
        self.assertTrue(self.sched.acknowledge(lease))
        return lease

    def _remote_failed_turn(self, live, lane, wait_s=45.0):
        self._submit(lanes=(lane,))
        lease = self.sched.reserve(live)
        self.assertIsNotNone(lease)
        self.assertEqual(lease.lane, lane)
        self.assertTrue(self.sched.dispatch(lease))
        self.assertTrue(self.sched.sent(lease))
        self.now[0] += wait_s
        self.assertTrue(self.sched.finish(lease, "failed"))
        self.assertTrue(self.sched.acknowledge(lease))
        return lease

    def test_health_score_ranks_recent_history_only_with_matching_generation(self):
        live = {"A": "genA", "B": "genB"}
        self._remote_failed_turn(live, "A")
        self._complete_turn(live, "A", pickup_s=1)
        self._complete_turn(live, "B", pickup_s=1)
        diag = self.sched.lane_diagnostics(live)
        self.assertEqual(diag["A"]["consecutive_misses"], 0)
        self.assertEqual((diag["A"]["observations"], diag["A"]["score"]), (2, 85))
        self.assertEqual((diag["B"]["observations"], diag["B"]["score"]), (1, 100))
        self._submit()
        self.assertEqual(self.sched.reserve(live).lane, "B")
        reset = self.sched.lane_diagnostics({"A": "new"})["A"]
        self.assertEqual((reset["observations"], reset["score"]), (0, 75))
        self.now[0] += HEALTH_WINDOW_SECONDS + 1
        for info in self.sched.lane_diagnostics(live).values():
            self.assertEqual((info["observations"], info["score"]), (0, 75))

    def test_single_miss_deprioritizes_without_hard_cooldown(self):
        live = {"A": "genA", "B": "genB"}
        self._complete_turn(live, "A", pickup_s=12.0)
        self._complete_turn(live, "B", pickup_s=8.0)
        self._unclaimed_timeout_turn(live, "B", wait_s=75.0)

        diag = self.sched.lane_diagnostics(live)
        self.assertEqual(diag["B"]["completed"], 1)
        self.assertEqual(diag["B"]["cancelled"], 1)
        self.assertEqual(diag["B"]["timed_out"], 1)
        self.assertEqual(diag["B"]["consecutive_misses"], 1)
        self.assertTrue(diag["B"]["missed"])
        self.assertFalse(diag["B"]["in_cooldown"])
        self.assertEqual(diag["B"]["status"], "degraded")

        # Both free: healthy A beats degraded B even with prefer_success=False
        self._submit(lanes=("A", "B"))
        lease1 = self.sched.reserve(live)
        self.assertEqual(lease1.lane, "A")

        # A is held busy, B has only 1 miss (not yet in cooldown): B can take overflow
        self._submit(lanes=("A", "B"))
        lease2 = self.sched.reserve(live)
        self.assertEqual(lease2.lane, "B")

    def test_consecutive_misses_trigger_bounded_cooldown_and_protect_multi_lane(self):
        live = {"A": "genA", "B": "genB"}
        self._complete_turn(live, "A", pickup_s=6.0)
        self._complete_turn(live, "B", pickup_s=6.0)

        # Two consecutive misses on lane B -> enters 60s cooldown
        self._unclaimed_timeout_turn(live, "B", wait_s=75.0)
        self._remote_failed_turn(live, "B", wait_s=45.0)

        diag = self.sched.lane_diagnostics(live)
        self.assertEqual(diag["B"]["consecutive_misses"], 2)
        self.assertEqual(diag["B"]["cancelled"], 1)
        self.assertEqual(diag["B"]["failed"], 1)
        self.assertEqual(diag["B"]["timed_out"], 2)
        self.assertTrue(diag["B"]["missed"])
        self.assertTrue(diag["B"]["in_cooldown"])
        self.assertAlmostEqual(diag["B"]["cooldown_remaining"], COOLDOWN_BASE_SECONDS, delta=0.1)
        self.assertEqual(diag["B"]["status"], "cooldown")

        # Job 1 reserves healthy lane A
        self._submit(lanes=("A", "B"))
        lease_a = self.sched.reserve(live)
        self.assertEqual(lease_a.lane, "A")

        # Job 2 allows A or B; A is busy and B is cooling -> MUST wait for healthy A
        self._submit(lanes=("A", "B"))
        self.assertIsNone(self.sched.reserve(live))

        # Single-lane job targeting ONLY B is NEVER blocked by cooldown
        self._submit(lanes=("B",))
        single_b = self.sched.reserve(live)
        self.assertIsNotNone(single_b)
        self.assertEqual(single_b.lane, "B")
        self.sched.dispatch(single_b)
        self.sched.sent(single_b)
        self.now[0] += 40.0
        self.sched.finish(single_b, "failed")
        self.sched.acknowledge(single_b)

        # 3rd consecutive miss doubles cooldown to 120s
        diag3 = self.sched.lane_diagnostics(live)
        self.assertEqual(diag3["B"]["consecutive_misses"], 3)
        self.assertAlmostEqual(diag3["B"]["cooldown_remaining"], 120.0, delta=0.1)

        # Cap check: 6 consecutive misses never exceeds COOLDOWN_MAX_SECONDS (300s)
        for _ in range(3):
            self._unclaimed_timeout_turn(live, "B", wait_s=50.0)
        diag_cap = self.sched.lane_diagnostics(live)
        self.assertEqual(diag_cap["B"]["consecutive_misses"], 6)
        self.assertLessEqual(diag_cap["B"]["cooldown_remaining"], COOLDOWN_MAX_SECONDS)
        self.assertAlmostEqual(diag_cap["B"]["cooldown_remaining"], COOLDOWN_MAX_SECONDS, delta=0.1)

        # Advancing clock past bounded cooldown re-enables B for overflow while A is busy
        self.now[0] += COOLDOWN_MAX_SECONDS + 1.0
        diag_after = self.sched.lane_diagnostics(live)
        self.assertFalse(diag_after["B"]["in_cooldown"])
        self.assertTrue(diag_after["B"]["missed"])  # Still degraded until success or 900s window

        overflow = self.sched.reserve(live)
        self.assertIsNotNone(overflow)
        self.assertEqual(overflow.lane, "B")
        # Completing a turn immediately clears B's miss streak and restores healthy status
        self.sched.dispatch(overflow)
        self.sched.sent(overflow)
        self.now[0] += 5.0
        self.sched.taken(overflow)
        self.sched.finish(overflow, "completed")
        self.sched.acknowledge(overflow)

        diag_ok = self.sched.lane_diagnostics(live)
        self.assertEqual(diag_ok["B"]["consecutive_misses"], 0)
        self.assertFalse(diag_ok["B"]["missed"])
        self.assertFalse(diag_ok["B"]["in_cooldown"])
        self.assertEqual(diag_ok["B"]["status"], "healthy")

        # Cleanup held A
        self.sched.dispatch(lease_a)
        self.sched.finish(lease_a, "completed")
        self.sched.acknowledge(lease_a)

    def test_all_eligible_lanes_cooling_never_deadlocks_and_new_generation_resets(self):
        live = {"A": "genA", "B": "genB"}
        # Interleave so both A (streak 2, 60s cooldown) and B (streak 3, 120s cooldown)
        # remain simultaneously inside their active cooldown windows.
        self._unclaimed_timeout_turn(live, "B", wait_s=36.0)
        self._unclaimed_timeout_turn(live, "A", wait_s=36.0)
        self._unclaimed_timeout_turn(live, "B", wait_s=36.0)
        self._unclaimed_timeout_turn(live, "A", wait_s=36.0)
        self._unclaimed_timeout_turn(live, "B", wait_s=36.0)  # B has 3 misses vs A's 2

        diag = self.sched.lane_diagnostics(live)
        self.assertTrue(diag["A"]["in_cooldown"])
        self.assertTrue(diag["B"]["in_cooldown"])

        # Both cooling: must still reserve least-degraded lane (A with streak 2 < B streak 3)
        self._submit(lanes=("A", "B"))
        picked = self.sched.reserve(live)
        self.assertIsNotNone(picked)
        self.assertEqual(picked.lane, "A")
        self.sched.dispatch(picked)
        self.sched.finish(picked, "completed")
        self.sched.acknowledge(picked)

        # New generation for B resets its diagnostics completely
        rebound = {"A": "genA", "B": "genB_v2"}
        diag_rebound = self.sched.lane_diagnostics(rebound)
        self.assertEqual(diag_rebound["B"]["consecutive_misses"], 0)
        self.assertFalse(diag_rebound["B"]["missed"])
        self.assertFalse(diag_rebound["B"]["in_cooldown"])
        self.assertFalse(self.sched.lane_health(rebound)[1])

        # Expiry window clears old misses on original generation too
        self.now[0] += HEALTH_WINDOW_SECONDS + 1.0
        diag_expired = self.sched.lane_diagnostics(live)
        self.assertEqual(diag_expired["B"]["consecutive_misses"], 0)
        self.assertFalse(diag_expired["B"]["missed"])
        self.assertFalse(diag_expired["B"]["in_cooldown"])

    def test_local_pre_dispatch_failures_and_fast_cancels_do_not_penalize_lane(self):
        live = {"A": "genA", "B": "genB"}
        # Local pre-dispatch failure (e.g. approval declined before dispatch())
        for _ in range(3):
            self._submit(lanes=("B",))
            lease = self.sched.reserve(live)
            self.assertEqual(lease.lane, "B")
            self.assertTrue(self.sched.finish(lease, "failed"))

        # Fast user cancel (< 35s)
        for _ in range(2):
            self._submit(lanes=("B",))
            lease = self.sched.reserve(live)
            self.sched.dispatch(lease)
            self.sched.sent(lease)
            self.now[0] += 5.0
            self.sched.cancel("owner", lease.id, local=True)
            self.sched.finish(lease, "cancelled")
            self.sched.acknowledge(lease)

        diag = self.sched.lane_diagnostics(live)
        self.assertEqual(diag["B"]["failed"], 3)
        self.assertEqual(diag["B"]["cancelled"], 2)
        self.assertEqual(diag["B"]["timed_out"], 0)
        self.assertEqual(diag["B"]["consecutive_misses"], 0)
        self.assertFalse(diag["B"]["missed"])
        self.assertFalse(diag["B"]["in_cooldown"])

    def test_timing_summary_preserves_legacy_lines_and_reports_lane_health(self):
        self.assertEqual(self.sched.timing_summary(), "暂无派发记录")
        live = {"A": "genA", "B": "genB"}
        self._complete_turn(live, "A", pickup_s=10.0, work_s=4.0, resumed=True)
        self._complete_turn(live, "A", pickup_s=14.0, work_s=6.0, resumed=True)
        self._unclaimed_timeout_turn(live, "B", wait_s=75.0)
        self._unclaimed_timeout_turn(live, "B", wait_s=75.0)

        summary = self.sched.timing_summary()
        self.assertIn("最近 4 次派发", summary)
        self.assertIn("P95 14.00", summary)
        self.assertIn("子助手续接成功 2/2", summary)
        self.assertIn("通道健康：", summary)
        self.assertIn("A[健康", summary)
        self.assertIn("B[冷却", summary)


class Phase2PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory(prefix="dw-preflight-"))
        self.workspace = Path(tmp)
        (self.workspace / phase2_preflight.AUTH_FILE_NAME).write_text(
            "offline fixture\nbridge.chat.a bridge_take bridge_reply WB_CHILD_V1 PROJECT_V2\n",
            encoding="utf-8",
        )

    def test_preflight_on_repo_passes_and_never_creates_repo_dist(self):
        dist_dir = REPO_ROOT / "site" / "dist"
        existed_before = dist_dir.exists()

        receipt = phase2_preflight.run_preflight(REPO_ROOT, self.workspace)
        self.assertTrue(receipt["ok"], json.dumps(receipt, indent=2, ensure_ascii=False))
        self.assertFalse(receipt["live_deployment_performed"])
        self.assertEqual(receipt["mode"], "offline_preflight")

        checks = receipt["checks"]
        self.assertTrue(checks["site_tests"]["ok"])
        self.assertGreaterEqual(checks["site_tests"]["pass_groups"], 17)
        self.assertTrue(checks["site_build"]["ok"])
        self.assertTrue(checks["site_build"]["dry_run_bundle"]["worker_sha256_matches"])
        self.assertEqual(checks["site_build"]["migration_count"], 6)
        self.assertTrue(checks["worker_capabilities"]["ok"])
        for flag in phase2_preflight.REQUIRED_WORKER_FLAGS:
            self.assertTrue(checks["worker_capabilities"]["flags"][flag], flag)
        self.assertTrue(checks["channel_a_auth_file"]["ok"])
        self.assertTrue(checks["channel_a_auth_file"]["exists"])
        self.assertEqual(checks["channel_a_auth_file"]["location"], "workspace_root")
        self.assertEqual(len(receipt["operator_checklist"]), 4)

        # Dry-run build must never pollute the live repository with site/dist/
        self.assertEqual(dist_dir.exists(), existed_before)

    def test_preflight_cli_json_and_missing_flag_detection(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-m", "scripts.phase2_preflight",
             "--workspace-root", str(self.workspace), "--json"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["ok"])

        # Synthetic repo missing replyPartial and auth file MUST fail honestly
        with tempfile.TemporaryDirectory(prefix="dw-preflight-neg-") as td:
            fake_ws = Path(td)
            fake_repo = fake_ws / "repo"
            shutil.copytree(REPO_ROOT / "site", fake_repo / "site")
            worker_js = fake_repo / "site" / "worker" / "index.js"
            worker_js.write_text(
                worker_js.read_text(encoding="utf-8").replace("replyPartial", "removedFlag"),
                encoding="utf-8",
            )
            neg = phase2_preflight.run_preflight(
                fake_repo, fake_ws, run_site_tests=False
            )
            self.assertFalse(neg["ok"])
            self.assertFalse(neg["checks"]["worker_capabilities"]["ok"])
            self.assertIn("replyPartial", neg["checks"]["worker_capabilities"]["missing_flags"])
            self.assertFalse(neg["checks"]["channel_a_auth_file"]["ok"])
            self.assertFalse(neg["checks"]["channel_a_auth_file"]["exists"])


class NativeL2RunnerTests(unittest.TestCase):
    def test_sanitize_report_scrubs_tokens_and_secrets(self):
        fake_sk = "sk-" + "proj-" + "ABCDEFGHIJKLMNOPQRSTUVWXYZ123456"
        fake_whsec = "whsec_" + "A" * 36
        raw = {
            "authorization": "Bearer super_secret_token_1234567890",
            "token": "abc",
            "nested": [
                f"leaked {fake_sk} in log",
                fake_whsec,
                "exact_ephemeral_token_value_999999",
            ],
            "ok": True,
        }
        cleaned = native_l2_runner.sanitize_report(
            raw, secrets_to_redact=("exact_ephemeral_token_value_999999",)
        )
        dumped = json.dumps(cleaned)
        self.assertEqual(cleaned["authorization"], "[REDACTED]")
        self.assertEqual(cleaned["token"], "[REDACTED]")
        for secret in (
            "super_secret_token_1234567890",
            fake_sk,
            fake_whsec,
            "exact_ephemeral_token_value_999999",
        ):
            self.assertNotIn(secret, dumped)

    def test_validate_loopback_base_url_blocks_remote_hosts(self):
        self.assertEqual(
            native_l2_runner.validate_loopback_base_url("http://127.0.0.1:8765/v1"),
            ("127.0.0.1", 8765, "/v1"),
        )
        self.assertEqual(
            native_l2_runner.validate_loopback_base_url("http://localhost:9123/v1"),
            ("localhost", 9123, "/v1"),
        )
        for bad in (
            "https://api.openai.com/v1",
            "http://example.com:8765/v1",
            "http://127.0.0.1:8765/v2",
            "http://user:pass@127.0.0.1:8765/v1",
            "http://127.0.0.1/v1",
            "https://127.0.0.1:8765/v1",
        ):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                native_l2_runner.validate_loopback_base_url(bad)

    def test_live_mode_requires_explicit_confirmation_and_url(self):
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "scripts.native_l2_runner", "--live"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_dry_run_all_scenarios_and_sanitized_report_output(self):
        with tempfile.TemporaryDirectory(prefix="dw-l2-report-") as td:
            report_path = Path(td) / "l2_dry_report.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "scripts.native_l2_runner",
                    "--dry-run",
                    "--json",
                    "--report",
                    str(report_path),
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=90,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"dry-run failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
            )
            report = json.loads(proc.stdout)
            file_report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report, file_report)
            self.assertTrue(report["ok"])
            self.assertEqual(report["mode"], "dry_run")
            self.assertEqual(report["evidence_level"], "L0_L1_DRY_RUN")
            self.assertFalse(report["live_dot_verified"])
            self.assertEqual(report["passed"], len(native_l2_runner.SCENARIO_ORDER))
            self.assertEqual(
                [s["name"] for s in report["scenarios"]],
                list(native_l2_runner.SCENARIO_ORDER),
            )
            self.assertNotIn("Bearer ", proc.stdout)


if __name__ == "__main__":
    unittest.main()
