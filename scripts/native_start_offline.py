"""Exercise workspace.main(['--api','--api-auto-approve']) without opening personal config or contacting Dot."""

import http.client
import json
import os
import secrets
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from windowbridge import responses_api, workspace


def run():
    with TemporaryDirectory(prefix="dw-native-start-") as td, ExitStack() as st:
        root = Path(td)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith("DOTWINDOW_") and k != "OPENAI_API_KEY"
        }
        token = secrets.token_urlsafe(36)
        env.update(DOTWINDOW_API_TOKEN=token, DOTWINDOW_API_LANE="A")
        st.enter_context(patch.dict(os.environ, env, clear=True))
        st.enter_context(
            patch.object(
                sys, "argv", ["windowbridge.workspace", "--api", "--api-auto-approve"]
            )
        )
        st.enter_context(patch.object(workspace, "profile", return_value=root))
        st.enter_context(
            patch.object(
                workspace, "settings", return_value=root / "empty-configuration"
            )
        )
        st.enter_context(
            patch.object(
                QMessageBox, "exec", side_effect=AssertionError("unexpected approval")
            )
        )
        st.enter_context(
            patch.object(
                QMessageBox,
                "warning",
                side_effect=AssertionError("unexpected launch warning"),
            )
        )
        st.enter_context(
            patch.object(
                workspace,
                "request",
                side_effect=AssertionError("would contact non-test transport"),
            )
        )
        launcher = st.enter_context(patch.object(workspace, "Launcher"))
        launcher.return_value.start.return_value = True
        create_window = workspace.Window
        start = responses_api.start
        counts = {"send": 0, "ack": 0}
        reports = []
        failures = []
        done = threading.Event()
        state = {}

        def window(history, _offline):
            w = create_window(history, offline=True)
            state["w"] = w
            # Keep the chat draft on B while only A accepts native API work.
            w.set_pool("AB")
            w.select("B")
            w.editor.setPlainText("preserved")

            def synthetic_transport(lane, op, _callback):
                if op == "send":
                    call = w.native_api.owned[lane]
                    counts[op] += 1
                    w.apply_state(
                        lane,
                        {
                            **state["ready"],
                            "mid": call.native_lease.mid,
                            "stage": "answered",
                            "kind": "send",
                            "seen": False,
                            "answer": "FIXTURE_OK",
                        },
                    )
                elif op == "ack":
                    counts[op] += 1
                    w.apply_state(
                        lane, {**w.states[lane], "seen": True, "answer": None}
                    )
                else:
                    raise AssertionError("unexpected synthetic operation: " + op)

            w.task = synthetic_transport
            return w

        st.enter_context(patch.object(workspace, "Window", new=window))

        def client(port):
            try:
                for path, body in [
                    ("/v1/responses", {"input": "synthetic"}),
                    (
                        "/v1/chat/completions",
                        {"messages": [{"role": "user", "content": "synthetic"}]},
                    ),
                ]:
                    cn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
                    try:
                        cn.request(
                            "POST",
                            path,
                            json.dumps({**body, "model": "dot-window"}),
                            {
                                "Authorization": "Bearer " + token,
                                "Content-Type": "application/json",
                            },
                        )
                        rsp = cn.getresponse()
                        obj = json.loads(rsp.read())
                        assert rsp.status == 200, obj
                        actual = (
                            obj["choices"][0]["message"]["content"]
                            if "choices" in obj
                            else obj["output"][0]["content"][0]["text"]
                        )
                        assert actual == "FIXTURE_OK", actual
                        reports.append((path, rsp.status))
                    finally:
                        cn.close()
            except Exception as err:  # noqa: BLE001 -- expose worker exceptions to process exit
                failures.append(str(err))
            finally:
                done.set()

        def opened(_port, key, **kwargs):
            assert kwargs.get("native") is True and kwargs["lanes"] == ("A",)
            server, runtime = start(0, key, **kwargs)

            def begin():
                w = state["w"]
                state["ready"] = {
                    "generation": "fixtureA",
                    "stage": "idle",
                    "sessionBound": True,
                    "passes": 2,
                    "expires": 1000 * (time.time() + 60),
                }
                w.apply_state("A", dict(state["ready"]))
                w.native_api.pump()
                threading.Thread(
                    target=client, args=(server.server_port,), daemon=True
                ).start()

            def check():
                if done.is_set():
                    QApplication.instance().quit()
                else:
                    QTimer.singleShot(20, check)

            QTimer.singleShot(0, begin)
            QTimer.singleShot(0, check)
            QTimer.singleShot(10000, QApplication.instance().quit)
            return server, runtime

        st.enter_context(patch.object(responses_api, "start", new=opened))
        workspace.main()
        assert not failures, failures
        assert reports == [("/v1/responses", 200), ("/v1/chat/completions", 200)], (
            reports
        )
        assert counts == {"send": 2, "ack": 2}, counts
        assert (
            state["w"].current == "B" and state["w"].editor.toPlainText() == "preserved"
        )
        return {
            "entry": "windowbridge.workspace --api --api-auto-approve",
            "synthetic_send": 2,
            "synthetic_ack": 2,
            "routes": dict(reports),
            "real_Dot_requests": 0,
        }


if __name__ == "__main__":
    print(json.dumps(run()))
