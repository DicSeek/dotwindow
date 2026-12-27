"""Release scorebook only. These synthetic rows are not end-to-end evidence."""

import unittest

from scripts.codex_parity_score import score


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.ids = [f"task{i:02}" for i in range(30)]

    def row(self, c="cli", r="dot", task=None, rep=1):
        return {
            "client": c,
            "route": r,
            "level": "L2" if r == "dot" else "L3",
            "result": "passed",
            "fixture": task or self.ids[0],
            "repetition": rep,
            "corrected": False,
            "elapsed_ms": 100,
            "contract": "a" * 64,
        }

    def test_missing_data_are_not_success(self):
        for runs in ([], [self.row()]):
            self.assertEqual(
                score(self.ids, runs)["by_client"]["cli"]["paired_point_thresholds"],
                "insufficient_evidence",
            )

    def test_reject_duplicate_or_simulated_receipts(self):
        for rows in (
            [self.row()] * 2,
            [{**self.row(), "level": "L1"}],
            [{**self.row(), "result": "unknown"}],
        ):
            with self.assertRaises(ValueError):
                score(self.ids, rows)

    def test_thresholds_do_not_merge_clients(self):
        rows = [
            self.row("cli", r, t, i)
            for r in ("dot", "official")
            for t in self.ids
            for i in range(1, 4)
        ]
        for row in rows[:4]:
            row["result"] = "timed_out"
        rows[4]["corrected"] = True
        res = score(self.ids, rows)["by_client"]
        self.assertEqual(res["cli"]["paired_point_thresholds"], "point_thresholds_met")
        self.assertEqual(res["cli"]["routes"]["dot"]["first"]["passed"], 85)
        self.assertEqual(
            res["desktop"]["paired_point_thresholds"], "insufficient_evidence"
        )
        rows[5]["result"] = "failed"
        self.assertEqual(
            score(self.ids, rows)["by_client"]["cli"]["paired_point_thresholds"],
            "below_functional_threshold",
        )

    def test_mismatched_conditions_and_slow(self):
        rows = [
            self.row("cli", r, t, i)
            for r in ("dot", "official")
            for t in self.ids
            for i in range(1, 4)
        ]
        rows[0]["contract"] = "b" * 64
        self.assertEqual(
            score(self.ids, rows)["by_client"]["cli"]["paired_point_thresholds"],
            "insufficient_evidence",
        )
        rows[0]["contract"] = "a" * 64
        for row in rows[:90]:
            row["elapsed_ms"] = 201
        self.assertEqual(
            score(self.ids, rows)["by_client"]["cli"]["paired_point_thresholds"],
            "functional_only",
        )
