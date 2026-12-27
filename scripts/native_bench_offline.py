"""Measure native loopback API latency with an immediate synthetic Dot; no real requests."""

import argparse
import http.client
import json
import math
import secrets
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import perf_counter, sleep

from windowbridge.api.bridge import complete

from .native_w01_native import native_start


def summarize(samples):
    values = sorted(samples)
    if not values:
        return None

    def q(frac):
        return round(1000 * values[math.ceil(frac * len(values)) - 1], 3)

    return {"n": len(values), "p50_ms": q(0.50), "p95_ms": q(0.95), "max_ms": q(1)}


def measure(count, warm, *, background=False):
    with TemporaryDirectory(prefix="dotwindow-bench-") as scratch:
        token = secrets.token_urlsafe(36)
        server, runtime = native_start(token, scratch)
        headers = {
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
        }
        reqbody = {
            "model": "dot-window",
            "input": "x" * 1024,
            "store": bool(background),
        }
        if background:
            reqbody["background"] = True
        payload = json.dumps(reqbody).encode()
        results = {}
        failed = []
        stop = Event()
        gate = Lock()
        live = {}
        original = runtime.admit

        def admit(call, *args, **kwargs):
            with gate:
                value = original(call, *args, **kwargs)
                live[id(call)] = perf_counter()
                return value

        runtime.admit = admit

        def respond():
            try:
                while not stop.is_set():
                    with gate:
                        pair = runtime.get_for({"A": "bench-generation"})
                        if pair:
                            call, lane = pair
                            delay = perf_counter() - live.pop(id(call))
                    if not pair:
                        stop.wait(0.001)
                        continue
                    if not runtime.dispatch(call):
                        raise RuntimeError("unexpected dispatch error")
                    call.route = (
                        lane,
                        call.native_lease.generation,
                        call.native_lease.mid,
                    )
                    call.native_notified = True
                    runtime.sent(call)
                    runtime.taken(call)
                    call.native_receipt_at = runtime.scheduler.clock()
                    if not call.finish(200, complete(call, "fixed")):
                        raise RuntimeError("failed to commit synthetic reply")
                    runtime.acknowledge(call)
                    with gate:
                        results[call.native_rid] = delay
            except Exception as exc:  # noqa: BLE001 - propagate every background failure to the test runner
                failed.append(type(exc).__name__)

        def exchange(method, path, body=None):
            cn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            try:
                t0 = perf_counter()
                cn.request(method, path, body, headers)
                resp = cn.getresponse()
                raw = resp.read()
                wall = perf_counter() - t0
                data = json.loads(raw)
                if resp.status != 200:
                    raise RuntimeError(
                        "HTTP {}: {}".format(
                            resp.status, data.get("error", {}).get("code")
                        )
                    )
                return data, wall
            finally:
                cn.close()

        worker = Thread(target=respond, daemon=True)
        worker.start()
        walls = []
        queues = []
        outside = []
        try:
            for ix in range(warm + count):
                data, wall = exchange("POST", "/v1/responses", payload)
                rid = data["id"]
                if background:
                    # Exclude readback from acceptance latency; still validate actual completion.
                    deadline = perf_counter() + 10
                    while (
                        data.get("status") not in ("completed", "failed")
                        and perf_counter() < deadline
                    ):
                        data, _ = exchange("GET", "/v1/responses/" + rid)
                        if data.get("status") != "completed":
                            sleep(0.005)
                if (
                    data.get("status") != "completed"
                    or data["output"][0]["content"][0]["text"] != "fixed"
                ):
                    raise RuntimeError("invalid synthetic completion")
                end = perf_counter() + 3
                while True:
                    with gate:
                        queued = results.pop(rid, None)
                    if queued is not None:
                        break
                    if failed or perf_counter() >= end:
                        raise RuntimeError("no matching receipt")
                    sleep(0.001)
                if ix >= warm:
                    walls.append(wall)
                    queues.append(queued)
                    if not background:
                        outside.append(wall - queued)
                # This authenticated report is sent only after reading and checking the payload.
                # It is excluded from the client's original wall-clock latency sample.
                exchange("POST", "/v1/dotwindow/receipts/" + rid, b"{}")
            report = runtime.scheduler.timing_summary()
        finally:
            stop.set()
            worker.join(2)
            server.shutdown()
            server.server_close()
        if failed or worker.is_alive():
            raise RuntimeError("fixture failed")
        return {
            "route": "native",
            "backend": "synthetic",
            "input_utf8_bytes": 1024,
            "warmups": warm,
            "mode": "background_accept" if background else "synchronous",
            "queue_sample": "local admit-return to exact lease",
            "http_wall": summarize(walls),
            "queue_wait": summarize(queues),
            "observed_timing": report.splitlines(),
            "http_wall_minus_queue": summarize(outside),
            "operation_failures": 0,
        }


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--count", type=int, default=1000)
    p.add_argument("--warm", type=int, default=20)
    p.add_argument("--background", action="store_true")
    args = p.parse_args()
    if not (1 <= args.count <= 1000 and 0 <= args.warm <= 50):
        p.error("valid bounds: count 1..1000, warm 0..50")
    print(json.dumps(measure(args.count, args.warm, background=args.background)))
