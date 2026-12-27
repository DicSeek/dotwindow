"""Explicit live smoke test. Uses only synthetic data and already verified, free lanes."""

import base64, concurrent.futures, json, secrets, threading, time, sys
from openai import OpenAI
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QTimer, QByteArray, QBuffer, QIODevice
from PySide6.QtGui import QImage
from windowbridge.workspace import Window, History, request
from windowbridge.responses_api import start
from windowbridge.api.workspace_controller import NativeController


def main():
    synthetic = sys.argv[1:] == ["--live-a-synthetic"]
    single = synthetic or sys.argv[1:] == ["--live-a-image-json"]
    if not single and sys.argv[1:] != ["--live-ab"]:
        raise SystemExit("Explicit --live-ab required")
    app = QApplication([])
    w = Window(History(":memory:"), offline=True)
    candidates = "A" if single else "AB"
    with concurrent.futures.ThreadPoolExecutor(2) as pool:
        w.states = dict(zip(candidates, pool.map(request, candidates)))
    lanes = tuple(l for l in candidates if w.available(l))
    print("available", lanes)
    if not lanes:
        raise SystemExit(2)
    token = secrets.token_urlsafe(32)
    server, rt = start(
        0,
        token,
        native=True,
        native_timeout=300,
        lanes=lanes,
        allowed_functions=("echo_test",),
    )
    class SyntheticController(NativeController):
        def consent(self, call, detail, *, returning=False):
            if not call.live():
                return False
            if returning:
                rows = json.loads(detail)
                return (len(rows)==1 and rows[0].get("name")=="echo_test"
                        and json.loads(rows[0]["arguments"])=={"value":"test"})
            return any(x in call.text for x in ("What color is the square?",
                "Return just a JSON object with value equal to 31 plus 16.",
                "Propose one echo_test call with value test.")) and token not in call.text
    controller = SyntheticController if synthetic else NativeController
    ctl = w.native_api = controller(w, rt, lanes, True, ("echo_test",))
    finished = threading.Event()
    results = {}
    seen = set()

    def drive():
        ctl.pump()
        if len(ctl.owned) == 2:
            results["overlap"] = True
        for lane in lanes:
            s = w.states[lane]
            mark = (lane, s.get("stage"), s.get("seen"), w.busy.get(lane))
            if mark not in seen:
                print(mark)
                seen.add(mark)
            if (
                ctl.is_held(lane)
                and lane not in w.busy
                and w.next[lane] <= time.monotonic()
            ):
                w.task(lane, "poll", lambda l=lane: request(l))
        if finished.is_set() and not w.busy and not any(map(ctl.is_held, lanes)):
            app.quit()

    timer = QTimer()
    timer.timeout.connect(drive)
    timer.start(100)
    ctl.pump()

    def run():
        with OpenAI(
            api_key=token,
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            max_retries=0,
            timeout=320,
        ) as client:

            def create(inp, **kw):
                return client.responses.create(
                    model="dot-window", store=False, input=inp, **kw
                )

            def case(name, fn):
                try:
                    results[name] = bool(fn())
                except Exception as e:
                    results[name] = False
                    print(name, type(e).__name__, getattr(e, "code", None))
                print(name, results[name])

            def picture():
                img = QImage(200, 200, QImage.Format_RGB32)
                img.fill(0x00FF00)
                b = QByteArray()
                buf = QBuffer(b)
                buf.open(QIODevice.WriteOnly)
                img.save(buf, "PNG")
                url = "data:image/png;base64," + base64.b64encode(bytes(b)).decode()
                return (
                    create(
                        [
                            dict(
                                role="user",
                                content=[
                                    dict(
                                        type="input_text",
                                        text="What color is the square? Answer in one English word.",
                                    ),
                                    dict(type="input_image", image_url=url),
                                ],
                            )
                        ]
                    )
                    .output_text.strip()
                    .lower()
                    == "green"
                )

            def strict():
                fmt = dict(
                    type="json_schema",
                    name="check",
                    strict=True,
                    schema=dict(
                        type="object",
                        properties=dict(value=dict(type="integer")),
                        required=["value"],
                        additionalProperties=False,
                    ),
                )
                return json.loads(
                    create(
                        "Return just a JSON object with value equal to 31 plus 16.",
                        text=dict(format=fmt),
                    ).output_text
                ) == {"value": 47}

            def tools():
                challenge = "ECHO_" + secrets.token_hex(16)
                specs = [
                    dict(
                        type="function",
                        name="echo_test",
                        strict=True,
                        parameters=dict(
                            type="object",
                            properties=dict(value=dict(type="string")),
                            required=["value"],
                            additionalProperties=False,
                        ),
                    )
                ]
                history = [
                    dict(
                        role="user",
                        content="Propose one echo_test call with value test. After the result, reply with exactly the returned string.",
                    )
                ]
                first = create(history, tools=specs, tool_choice="required")
                (call,) = first.output
                if call.name != "echo_test" or json.loads(call.arguments) != {
                    "value": "test"
                }:
                    return False
                history.extend(
                    [
                        call,
                        dict(
                            type="function_call_output",
                            call_id=call.call_id,
                            output=challenge,
                        ),
                    ]
                )
                return (
                    create(history, tools=specs, tool_choice="none").output_text.strip()
                    == challenge
                )

            with concurrent.futures.ThreadPoolExecutor(len(lanes)) as pool:
                tasks = [
                    pool.submit(case, n, f)
                    for n, f in (("image", picture), ("strict", strict))
                ]
                for t in tasks:
                    t.result()
            if not single or synthetic:
                case("tools", tools)
        finished.set()

    threading.Thread(target=run, daemon=True).start()
    QTimer.singleShot(990000, app.quit)
    app.exec()
    server.shutdown()
    server.server_close()
    print(results)
    if not finished.is_set() or not all(
        results.get(k)
        for k in (
            ("image","strict","tools") if synthetic else ("image", "strict") if single else ("overlap", "image", "strict", "tools")
        )
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
