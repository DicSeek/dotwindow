"""Score a frozen, pre-registered, de-identified trial roster. This never launches a client."""

import argparse
import json
import math
import re
from pathlib import Path

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}\Z")
CLIENT = ("cli", "desktop")
ROUTE = ("dot", "official")
STATUSES = {"passed", "failed", "timed_out", "unexpected_intervention", "cancelled"}
MAX_BYTES = 4 * 1024 * 1024


def parse(path):
    with Path(path).open("rb") as f:
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("trial data exceeds limit")

    def unique(pairs):
        out = {}
        for k, v in pairs:
            if k in out:
                raise ValueError("duplicate field")
            out[k] = v
        return out

    return json.loads(raw, object_pairs_hook=unique)


def ratio(k, n):
    if not n:
        return {"passed": k, "recorded": n, "rate": None, "wilson_95": None}
    p, z = k / n, 1.95996398454
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    rad = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return {
        "passed": k,
        "recorded": n,
        "rate": p,
        "wilson_95": [max(0, mid - rad), min(1, mid + rad)],
    }


def pct(values, p):
    if not values:
        return None
    return sorted(values)[max(0, math.ceil(len(values) * p) - 1)]


def score(roster, runs):
    if (
        not isinstance(roster, list)
        or len(roster) != 30
        or not all(isinstance(x, str) and ID.fullmatch(x) for x in roster)
        or len(set(roster)) != 30
    ):
        raise ValueError("expected 30 distinct pre-registered fixture IDs")
    if not isinstance(runs, list) or len(runs) > 360:
        raise ValueError("invalid trial list")
    seen, results = set(), {}
    shape = {
        "client",
        "route",
        "level",
        "fixture",
        "repetition",
        "result",
        "corrected",
        "elapsed_ms",
        "contract",
    }
    for row in runs:
        if not isinstance(row, dict) or row.keys() != shape:
            raise ValueError("malformed trial row")
        c, r, task, rep, status = (
            row[k] for k in ("client", "route", "fixture", "repetition", "result")
        )
        if (
            c not in CLIENT
            or r not in ROUTE
            or task not in roster
            or type(rep) is not int
            or rep not in (1, 2, 3)
        ):
            raise ValueError("trial outside frozen matrix")
        if (
            row["level"] != {"dot": "L2", "official": "L3"}[r]
            or status not in STATUSES
            or type(row["corrected"]) is not bool
        ):
            raise ValueError("unsupported evidence level or status")
        if not isinstance(row["contract"], str) or not re.fullmatch(
            r"[a-f0-9]{64}", row["contract"]
        ):
            raise ValueError("expected blinded contract fingerprint")
        t = row["elapsed_ms"]
        if type(t) is not int or not 0 < t < 7 * 86400 * 1000:
            raise ValueError("invalid timing")
        if row["corrected"] and status != "passed":
            raise ValueError("a correction is only a distinct successful outcome")
        key = (c, r, task, rep)
        if key in seen:
            raise ValueError(
                "duplicate trial; never replace a failed attempt with its rerun"
            )
        seen.add(key)
        results.setdefault((c, r), []).append(row)
    output = {}
    for c in CLIENT:
        routes = {}
        for r in ROUTE:
            rows = results.get((c, r), [])
            rows_pass = [x for x in rows if x["result"] == "passed"]
            routes[r] = {
                "target": 90,
                "missing": 90 - len(rows),
                "first": ratio(sum(not x["corrected"] for x in rows_pass), len(rows)),
                "after_correction": ratio(len(rows_pass), len(rows)),
                "median_elapsed_ms": pct([x["elapsed_ms"] for x in rows], 0.5),
                "p95_elapsed_ms": pct([x["elapsed_ms"] for x in rows], 0.95),
            }
        d, o = routes["dot"], routes["official"]
        d_contract = {
            (row["fixture"], row["repetition"]): row["contract"]
            for row in results.get((c, "dot"), [])
        }
        o_contract = {
            (row["fixture"], row["repetition"]): row["contract"]
            for row in results.get((c, "official"), [])
        }
        if d["missing"] or o["missing"] or d_contract != o_contract:
            verdict = "insufficient_evidence"
        else:
            ok = (
                d["after_correction"]["passed"] >= 86
                and d["after_correction"]["passed"]
                >= o["after_correction"]["passed"] - 4
            )
            speed = (
                d["median_elapsed_ms"] <= 1.5 * o["median_elapsed_ms"]
                and d["p95_elapsed_ms"] <= 2 * o["p95_elapsed_ms"]
            )
            verdict = (
                "point_thresholds_met"
                if ok and speed
                else "functional_only"
                if ok
                else "below_functional_threshold"
            )
        output[c] = {"routes": routes, "paired_point_thresholds": verdict}
    return {
        "aggregate_claim": "none; this compares recorded absolute rates and timing, not statistical equivalence",
        "trials_expected": 360,
        "trials_recorded": len(runs),
        "by_client": output,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "roster", type=Path, help="JSON list of 30 pre-registered fixture IDs"
    )
    ap.add_argument(
        "runs",
        type=Path,
        help="JSON list of independently verified, de-identified outcomes",
    )
    arg = ap.parse_args()
    print(
        json.dumps(score(parse(arg.roster), parse(arg.runs)), indent=2, sort_keys=True)
    )
