"""W01, original Python and Node clients -> real loopback HTTP -> synthetic Dot.

Not an online, model, Qt, streaming-latency or function acceptance test.
Run as a module from the repository root with optional test-only SDKs installed.
The server port and fake credentials are generated internally, never user supplied.
"""

import argparse
import json
import os
import queue
import secrets
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread

from windowbridge.responses_api import completed, start

MODEL = "dot-window"
ANSWER = '窗桥 🪟\n{"ok":true}'
PROMPT = "W01: offline marker"
ROOT = Path(__file__).resolve().parents[1]


def require(value, message):
    if not value:
        raise RuntimeError(message)


def python_checks(url, token):
    import openai

    require(openai.__version__ == "3.74.1", "expected openai Python 3.74.1")
    with openai.OpenAI(
        base_url=url,
        api_key=token,
        timeout=12,
        max_retries=0,
        http_client=openai.DefaultHttpxClient(trust_env=False),
    ) as client:
        require(MODEL in [m.id for m in client.models.list()], "models.list")
        require(client.models.retrieve(MODEL).id == MODEL, "models.retrieve")
        r = {"model": MODEL, "input": PROMPT, "store": False}
        c = {"model": MODEL, "messages": [{"role": "user", "content": PROMPT}]}
        require(client.responses.create(**r).output_text == ANSWER, "responses.create")
        with client.responses.stream(**r) as response_stream:
            events = list(response_stream)
            require(
                sum(e.type == "response.completed" for e in events) == 1,
                "Responses terminal",
            )
            require(
                "".join(
                    e.delta for e in events if e.type == "response.output_text.delta"
                )
                == ANSWER,
                "Responses deltas",
            )
            require(
                response_stream.get_final_response().output_text == ANSWER,
                "Responses aggregation",
            )
        require(
            client.chat.completions.create(**c).choices[0].message.content == ANSWER,
            "chat.create",
        )
        with client.chat.completions.create(**c, stream=True) as chat_stream:
            chunks = list(chat_stream)
            require(
                "".join(x.choices[0].delta.content or "" for x in chunks) == ANSWER,
                "Chat deltas",
            )
            require(
                [
                    x.choices[0].finish_reason
                    for x in chunks
                    if x.choices[0].finish_reason
                ]
                == ["stop"],
                "Chat terminal",
            )
    return {"SDK": openai.__version__, "cases": 6}


def run(profile, node_modules):
    token = secrets.token_urlsafe(36)
    errors, dispatches = [], []
    stop = Event()
    with TemporaryDirectory(prefix="dotwindow-acceptance-") as scratch:
        if profile == "advanced":
            server, pending = start(0, token, sdk=True, advanced=True)
        else:
            # Native ledger is isolated even if the operator set a real LOCALAPPDATA.
            from .native_w01_native import native_start

            server, pending = native_start(token, scratch)

        def feeder():
            try:
                while not stop.is_set():
                    if profile == "advanced":
                        try:
                            call = pending.get(timeout=0.05)
                        except queue.Empty:
                            continue
                        call.route = ("A", "fixture-gen", call.id)
                        dispatches.append(call.id)
                        call.finish(200, completed(call, ANSWER))
                    else:
                        from .native_w01_native import native_one

                        if not native_one(pending, ANSWER, dispatches):
                            stop.wait(0.015)
            except Exception as exc:  # noqa: BLE001 - propagate every background failure to the test runner
                errors.append(
                    type(exc).__name__ + ": " + str(exc).replace(token, "[fixture]")
                )

        thread = Thread(target=feeder, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            py = python_checks(url, token)
            node = shutil.which("node")
            require(node, "node not installed")
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k.upper()
                in {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "TEMP", "TMP"}
            }
            child = subprocess.run(
                [node, str(ROOT / "scripts/native_w01_node.cjs"), str(node_modules)],
                input=json.dumps(
                    {
                        "url": url,
                        "token": token,
                        "model": MODEL,
                        "answer": ANSWER,
                        "prompt": PROMPT,
                    }
                ),
                env=clean_env,
                capture_output=True,
                encoding="utf8",
                timeout=40,
                check=False,
            )
            require(
                child.returncode == 0,
                "Node W01 failed: " + child.stderr.replace(token, "[fixture]")[:700],
            )
            require(
                len(dispatches) == len(set(dispatches)) == 8,
                "expected eight distinct dispatches",
            )
            print(
                json.dumps(
                    {
                        "route": profile,
                        "backend": "synthetic",
                        "python": py,
                        "node": json.loads(child.stdout),
                        "unique_dispatches": len(dispatches),
                    },
                    ensure_ascii=True,
                )
            )
        finally:
            stop.set()
            server.shutdown()
            server.server_close()
            thread.join(2)
            require(not errors, f"fixture failed: {errors}")
            require(not thread.is_alive(), "fixture did not stop")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=("advanced", "native"), default="native")
    parser.add_argument(
        "--node-modules",
        type=Path,
        required=True,
        help="directory containing the pinned Node openai package",
    )
    args = parser.parse_args()
    run(args.profile, args.node_modules.resolve(strict=True))
