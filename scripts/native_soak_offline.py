"""Sustained, isolated native HTTP exercise with two synthetic lanes and a temporary DB."""

import argparse
import http.client
import json
import os
import secrets
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from windowbridge.api.bridge import complete
from windowbridge.api.http import start_native

LANES = {"A": "syntheticA", "B": "syntheticB"}
PRIORITIES = ("low", "normal", "high", "normal")
PATH = "/v1/responses"


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def exercise(root, batches, seconds):
    token = secrets.token_urlsafe(36)
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
    scheduler = root / "jobs.sqlite"
    started = time.monotonic()
    stats = {"batches": 0, "dispatches": 0, "receipts": 0, "restarts": 0,
             "peak_jobs": 0, "peak_outcomes": 0, "resubmissions": 0}

    def open_server():
        server, runtime = start_native(0, token, lanes=tuple(LANES), scheduler_path=scheduler,
                                       resource_path=root / "results.sqlite")
        runtime.verified_generations = dict(LANES)
        return server, runtime

    def request(method, path, body=None, **extra):
        conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=15)
        try:
            conn.request(method, path, None if body is None else json.dumps(body), {**headers, **extra})
            resp = conn.getresponse()
            data = json.loads(resp.read())
            if resp.status != 200:
                raise RuntimeError(f"unexpected HTTP status {resp.status} {(data.get('error') or {}).get('code')}")
            return data
        finally:
            conn.close()

    def dispatch(pair):
        call, lane = pair
        lease = call.native_lease
        require((lease.lane, lease.generation) == (lane, LANES[lane]), "wrong binding")
        require(rt.dispatch(call) and not rt.dispatch(call), "duplicate or missing intent")
        call.route = (lane, lease.generation, lease.mid)
        call.native_notified = True
        require(rt.sent(call) and rt.taken(call), "missing send or pickup")
        call.native_receipt_at = rt.scheduler.clock()
        require(call.finish(200, complete(call, "verified")), "missing completion")
        require(rt.acknowledge(call), "missing ACK")
        stats["dispatches"] += 1
        return lease.id

    def confirm(data):
        require(data["status"] == "completed" and data["output"][0]["content"][0]["text"] == "verified",
                "incorrect response")
        request("POST", "/v1/dotwindow/receipts/" + data["id"], {})
        stats["receipts"] += 1

    def check_db():
        rt.maintain()
        rt.idle_maintenance()
        with rt.scheduler.lock:
            db = rt.scheduler.db
            count = db.execute("SELECT count(*) FROM api4_jobs").fetchone()[0]
            require(count <= rt.scheduler.max_records and len(rt._outcomes) <= 4096, "unbounded cache")
            require(not rt.held_leases() and not rt.queued_calls(), "undrained work")
            require(not db.execute("SELECT 1 FROM api4_queue").fetchone(), "unconsumed outbox")
            require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "DB integrity")
            require(not db.execute("PRAGMA foreign_key_check").fetchone(), "orphaned rows")
            stats["peak_jobs"] = max(stats["peak_jobs"], count)
            stats["peak_outcomes"] = max(stats["peak_outcomes"], len(rt._outcomes))
            stats["db_bytes"] = scheduler.stat().st_size
        print(json.dumps(dict(stats, elapsed_s=round(time.monotonic() - started, 2))), flush=True)

    server, rt = open_server()
    print(json.dumps({"pid": os.getpid(), "target_batches": batches, "target_seconds": seconds}), flush=True)
    try:
        with ThreadPoolExecutor(len(PRIORITIES)) as pool:
            for batch in range(batches):
                if batch in {0, batches // 2}:
                    # One fully validated background request crosses a service restart.
                    body = {"model": "dot-window", "input": "restart", "background": True}
                    key = {"Idempotency-Key": f"soak-{batch}"}
                    rid = request("POST", PATH, body, **key)["id"]
                    before = rt.get_for(LANES)[0].native_lease if batch else None
                    server.shutdown()
                    server.server_close()
                    server, rt = open_server()
                    stats["restarts"] += 1
                    require(rt.restored == 1, "restart did not restore exactly one job")
                    require(request("POST", PATH, body, **key)["id"] == rid, "retry changed job")
                    pair = rt.get_for(LANES)
                    require(before is None or pair[0].native_lease == before, "lease changed")
                    require(dispatch(pair) == rid, "wrong restored job")
                    confirm(request("GET", PATH + "/" + rid))
                    require(request("POST", PATH, body, **key)["id"] == rid, "duplicate changed job")
                    require(rt.get_for(LANES) is None, "duplicate dispatch")
                    stats["resubmissions"] += 2
                # Two decoders are available. Keep four waiters live without
                # exceeding the separate pre-admission body decode budget.
                futures = []
                deadline = time.monotonic() + 10
                for i, priority in enumerate(PRIORITIES):
                    futures.append(pool.submit(request, "POST", PATH,
                                               {"model": "dot-window", "input": f"{batch}-{i}", "store": False},
                                               **{"X-DotWindow-Priority": priority}))
                    if i % 2:
                        while rt.queue_snapshot()["queued_total"] < len(futures):
                            for future in futures:
                                if future.done():
                                    future.result()
                                    raise RuntimeError("response without dispatch")
                            require(time.monotonic() < deadline, "admission timed out")
                            time.sleep(0.002)
                dispatched = set()
                for expected in ((2, 1), (1, 0)):
                    a, b = rt.get_for(LANES), rt.get_for(LANES)
                    require(a[1] != b[1] and rt.get_for(LANES) is None, "exclusive lane violation")
                    require((a[0].native_priority, b[0].native_priority) == expected, "priority inversion")
                    dispatched.update((dispatch(b), dispatch(a)))
                completed = [f.result(timeout=12) for f in futures]
                require(len(dispatched) == len(futures) and dispatched == {c["id"] for c in completed},
                        "response mismatch")
                for data in completed:
                    confirm(data)
                stats["batches"] += 1
                if (batch + 1) % 100 == 0:
                    check_db()
                # Pacing is relative to the start, so restart and disk delays count towards the run.
                delay = started + seconds * (batch + 1) / batches - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
        check_db()
        require(stats["dispatches"] == stats["receipts"] == batches * 4 + stats["restarts"], "incomplete run")
        return dict(stats, elapsed_s=round(time.monotonic() - started, 2), ok=True, real_dispatches=0)
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batches", type=int, default=3000)
    parser.add_argument("--seconds", type=int, default=1800)
    args = parser.parse_args()
    if args.batches < 2 or args.seconds < 0:
        parser.error("at least two batches and a non-negative duration are required")
    with tempfile.TemporaryDirectory(prefix="dw-soak-") as temp:
        result = exercise(Path(temp), args.batches, args.seconds)
    print(json.dumps(result))
