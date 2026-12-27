"""Exercise an actual unified loopback HTTP server with two pinned unmodified SDKs.

Supply an isolated, previously installed dependency directory. No packages are
installed, global CLI settings are untouched, and no real lane is contacted.
"""
import argparse
import json
import os
import queue
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ANSWER = "M0 \u7a97\u6865 \U0001f642\nsecond line"


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("sdk_dir", type=Path, help="directory containing pylibs/ and node_modules/openai/")
    p.add_argument("--legacy", action="store_true", help="advanced SDK mode instead of unified --api")
    args = p.parse_args()
    deps = args.sdk_dir.resolve(strict=True)
    repo = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(repo), str(deps / "pylibs")]
    node_package = deps / "node_modules" / "openai"
    import openai

    from windowbridge.responses_api import start
    from windowbridge.responses_protocol import completed

    if openai.__version__ != "3.74.1" or json.loads((node_package / "package.json").read_text())["version"] != "7.80.0":
        raise RuntimeError("Use the tested SDK lock: Python=3.74.1 and Node=7.80.0")
    token = secrets.token_urlsafe(40)
    from contextlib import ExitStack
    with ExitStack() as stack:
        folder = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        server, pending = start(0, token, **({"sdk": True, "advanced": True} if args.legacy else {
            "native": True, "scheduler_path": str(folder / "jobs.sqlite"),
            "resource_path": str(folder / "responses.sqlite"),
        }))
        stop = threading.Event()
        failure = []
        observed = []
        def synthesize():
            try:
                while not stop.is_set():
                    if args.legacy:
                        try:
                            call = pending.get(timeout=0.05)
                        except queue.Empty:
                            continue
                        call.finish(200, completed(call, ANSWER))
                    else:
                        got = pending.get_for({"A": "synthetic_gen"})
                        if not got:
                            stop.wait(0.005)
                            continue
                        call, lane = got
                        assert lane == "A" and pending.dispatch(call)
                        pending.sent(call)
                        pending.taken(call)
                        lease = call.native_lease
                        call.route = (lease.lane, lease.generation, lease.mid)
                        from windowbridge.api.bridge import complete
                        assert call.finish(200, complete(call, ANSWER))
                        assert pending.acknowledge(call)
                    observed.append(call.id)
            except (AssertionError, OSError, RuntimeError, ValueError) as exc:
                failure.append(exc)
        feed = threading.Thread(target=synthesize, daemon=True)
        feed.start()
        stack.callback(server.server_close)
        stack.callback(server.shutdown)
        stack.callback(feed.join, 2)
        stack.callback(stop.set)
        base_url = f"http://127.0.0.1:{server.server_port}/v1"
        c = stack.enter_context(openai.OpenAI(base_url=base_url, api_key=token, timeout=4, max_retries=0))
        text_req = {"model": "dot-window", "input": "wire fixture", "store": False}
        chat_req = {"model": "dot-window", "messages": [{"role": "user", "content": "wire fixture"}], "store": False}
        assert any(m.id == "dot-window" for m in c.models.list())
        assert c.models.retrieve("dot-window").id == "dot-window"
        ids = set()
        r = c.responses.create(**text_req)
        assert r.output_text == ANSWER and r._request_id
        ids.add(r._request_id)
        with c.responses.stream(**text_req) as stream:
            events = list(stream)
            assert len(events) == 8 and [e.sequence_number for e in events] == list(range(8))
            assert stream.get_final_response().output_text == ANSWER
        ch = c.chat.completions.create(**chat_req)
        assert ch.choices[0].message.content == ANSWER and ch._request_id and ch._request_id not in ids
        chunks = list(c.chat.completions.create(**chat_req, stream=True))
        assert len(chunks) == 3 and chunks[-1].choices[0].finish_reason == "stop"
        assert "".join(x.choices[0].delta.content or "" for x in chunks) == ANSWER

        # The Node child uses only synthetic data plus the generated disposable token.
        # It can only access this fixture server; do not read any real API credentials.
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "SYSTEMROOT", "PATH", "PATHEXT", "WINDIR", "TEMP", "TMP", "LANG"}}
        env.update({"M0_MODEL_URL": base_url, "M0_TOKEN": token})
        child = subprocess.run(["node", str(Path(__file__).with_name("sdk_matrix.cjs")), str(node_package)],
                               check=False, capture_output=True, encoding="utf-8", timeout=35, env=env)
        if child.returncode:
            raise AssertionError("Node SDK probe failed: " + child.stderr.replace(token, "[redacted]")[:700])
        for _ in range(40):
            if len(observed) >= 8 or failure:
                break
            time.sleep(0.01)
        assert not failure, failure
        assert len(observed) == len(set(observed)) == 8, "expected exactly one dispatch per inference request"
        print("Python 3.74.1 + Node 7.80.0: 12/12 (models and four wire paths per SDK), 8 unique synthetic sends; "
              + ("legacy advanced" if args.legacy else "native unified"))


if __name__ == "__main__":
    main()
