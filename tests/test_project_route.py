import json
import secrets
import subprocess
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

from windowbridge.api.agent_history import CallJournal
from windowbridge.api.agent_turn import AgentConfig, prepare_agent
from windowbridge.api.profiles import Profile
from windowbridge.api.project_programs import operation, program
from windowbridge.api.project_route import prepare, receipt
from windowbridge.children import choices
from windowbridge.responses_protocol import Invalid

TOOLS = [{
    "type": "namespace", "name": "functions", "tools": [{
        "type": "custom", "name": "exec", "format": {
            "type": "grammar", "syntax": "lark",
            "definition": "start: pragma_source | plain_source\npragma_source: PRAGMA_LINE NEWLINE SOURCE\nplain_source: SOURCE\n\nPRAGMA_LINE: /[ \\t]*\\/\\/ @exec:[^\\r\\n]*/\nNEWLINE: /\\r?\\n/\nSOURCE: /[\\s\\S]+/",
        },
    }],
}]


class ProjectRouteTests(unittest.TestCase):
    def setUp(self):
        self.journal = CallJournal()
        self.call = self.prepare("Read marker.txt.")

    def prepare(self, content, *, history=None):
        call = prepare_agent(
            {"model": "gpt-6.2-astra", "input": history or content, "store": False,
             "prompt_cache_key": "fixture", "tools": TOOLS},
            AgentConfig(frozenset({"functions.exec"})), self.journal, "owner",
            candidates=(("A", "gen"),),
        )
        call.astra_child = {"alias": "fixture", "model": "gpt-6.2-astra",
                            "effort": choices("gpt-6.2-astra")[0], "mid": "m"}
        call.native_lease = type("Lease", (), {"mid": "m"})()
        return prepare(call)

    def test_valid_read_is_client_custom_tool_call(self):
        call = self.call
        reply = json.dumps({"mid": "m", "alias": "fixture", "ok": True,
                            "handle": "handle", "model": "gpt-6.2-astra",
                            "reasoning_effort": call.astra_child["effort"],
                            "reply": json.dumps({"step": call.project_route.step, "op": "read", "path": "marker.txt", "offset": 0})})
        response = receipt(call, reply)
        action = response["output"][0]
        self.assertEqual(action["type"], "custom_tool_call")
        self.assertEqual((action["name"], action["namespace"]), ("exec", "functions"))
        self.assertIn("Get-Content", action["input"])
        self.journal.record((*call.agent_turn[0], "A", "gen"), call.agent_turn[1], [action])
        output = {"type": "custom_tool_call_output", "call_id": action["call_id"], "output": "client-value"}
        call = self.prepare(None, history=[{"role": "user", "content": "Read marker.txt."}, action, output])
        feedback = call.project_route.feedback()
        self.assertIn('"op":"read"', feedback)
        self.assertIn('"result":"client-value"', feedback)
        self.assertIn('"path":"marker.txt"', feedback)

    def test_invalid_route_never_becomes_a_client_action(self):
        step = self.call.project_route.step
        for reply in (
            {"step": "wrong", "op": "read", "path": "marker.txt"},
            {"step": step, "op": "read", "path": "../outside"},
            {"step": step, "op": "shell", "command": "whoami"},
            {"step": step, "op": "check", "name": "arbitrary shell"},
            {"step": step, "op": "read", "path": "marker.txt", "offset": -1},
        ):
            with self.subTest(reply=reply), self.assertRaises((Invalid, ValueError)):
                self.call.project_route.parse(json.dumps(reply))
            self.assertEqual(self.call.project_route.actions, ())

    def test_final_text_and_no_repeated_action(self):
        step = self.call.project_route.step
        with self.assertRaises(Invalid):
            from windowbridge.api.project_route import complete
            complete(self.call, "ordinary response")
        action = program({"step": step, "op": "check", "name": "fixture red-green-build"})
        self.assertIn("build.py", action)
        with self.assertRaises(ValueError):
            program({"step": step, "op": "check", "name": "arbitrary"})

    def test_plain_final_answer_terminates_the_route(self):
        response = receipt(self.call, json.dumps({
            "mid": "m", "alias": "fixture", "ok": True,
            "handle": "handle", "model": "gpt-6.2-astra",
            "reasoning_effort": self.call.astra_child["effort"],
            "reply": "The independently observed check passed.",
        }))
        self.assertEqual(response["status"], "completed")
        self.assertEqual(response["output"][0]["content"][0]["text"],
                         "The independently observed check passed.")

    def test_only_canonical_project_metadata_can_be_replayed(self):
        source = program({
            "step": self.call.project_route.step,
            "op": "read", "path": "marker.txt",
        })
        self.assertEqual(operation(source)["op"], "read")
        for invalid in (source.replace("marker.txt", "other.txt", 1),
                        source + "\ntext('tampered');", "text('ordinary custom input');"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                operation(invalid)

    def test_multiline_utf8_nested_path_and_offset_read_are_exact(self):
        step = self.call.project_route.step
        nested = program({"step": step, "op": "read", "path": "src/边界 文件.py", "offset": 64})
        self.assertEqual(operation(nested)["offset"], 64)
        self.assertEqual(operation(nested)["path"], "src/边界 文件.py")
        multiline = program({
            "step": step,
            "op": "replace",
            "path": "src/measure.py",
            "old": "a = 'x\\y'\nreturn 0 < n <= 8\n",
            "new": "a = '中文\\路径'\nreturn 0 <= n <= 8\n",
        })
        self.assertEqual(operation(multiline)["new"], "a = '中文\\路径'\nreturn 0 <= n <= 8\n")
        self.assertIn("FromBase64String", multiline)
        self.assertIn("StringSplitOptions", multiline)
        for bad_path in (".git/config", "a/../b.py", "/abs.py", "C:/x.py", "sub/secret.txt", "sub/file "):
            with self.subTest(bad_path=bad_path), self.assertRaises(ValueError):
                program({"step": step, "op": "read", "path": bad_path})

    def test_durable_project_continuation_survives_restart_and_rejects_fork(self):
        from windowbridge.api.ledger import Ledger
        from windowbridge.api.project_route import ProjectContinuations, envelope

        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "project.sqlite"
            store = ProjectContinuations(ledger=Ledger(db))
            first = self.prepare("Read marker.txt.")
            first.route = ("A", "gen", "m")
            first.agent_turn = ((*first.agent_turn[0], "A", "gen"), first.agent_turn[1], first.agent_turn[2])
            first_reply = json.dumps({
                "mid": "m", "alias": first.astra_child["alias"], "ok": True,
                "handle": "durable_handle", "model": "gpt-6.2-astra",
                "reasoning_effort": first.astra_child["effort"],
                "reply": json.dumps({"step": first.project_route.step, "op": "read", "path": "marker.txt"}),
            })
            resp = receipt(first, first_reply)
            action = resp["output"][0]
            self.journal.record(first.agent_turn[0], first.agent_turn[1], [action])
            saved = store.remember(first, [action], now=100.0)
            self.assertIsNotNone(saved)
            self.assertNotIn(b"Read marker.txt.", db.read_bytes())

            # Reopen after restart; valid delta matches and preserves alias.
            reopened = ProjectContinuations(ledger=Ledger(db))
            output = {"type": "custom_tool_call_output", "call_id": action["call_id"], "output": "MARKER_VALUE"}
            second = self.prepare(None, history=[{"role": "user", "content": "Read marker.txt."}, action, output])
            claimed = reopened.claim(second, now=150.0, lane="A", generation="gen")
            self.assertEqual(second.resume_status, "hit")
            self.assertGreater(second.resume_saved_bytes, 0)
            self.assertIsNotNone(claimed)
            self.assertEqual(second.astra_child["handle"], "durable_handle")
            self.assertEqual(second.astra_child["alias"], first.astra_child["alias"])
            wire = envelope(second, "m2")
            self.assertIn('"op": "resume"', wire)
            self.assertNotIn("你是 Dot 项目助手", wire)
            self.assertIn("MARKER_VALUE", wire)

            # One-shot claim consumed the cursor; a second attempt or wrong generation falls back cleanly.
            third = self.prepare(None, history=[{"role": "user", "content": "Read marker.txt."}, action, output])
            self.assertIsNone(reopened.claim(third, now=151.0, lane="A", generation="gen"))
            self.assertEqual(third.resume_miss_reason, "no_candidate")
            cold_wire = envelope(third, "m3")
            self.assertIn('"op": "create"', cold_wire)
            self.assertIn("你是 Dot 项目助手", cold_wire)
            self.assertIn("MARKER_VALUE", cold_wire)

    def test_environment_context_with_local_path_is_stripped(self):
        call = self.prepare(
            None,
            history=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": "<environment_context>\n  <cwd>C:\\Users\\secret\\repo</cwd>\n</environment_context>",
                        },
                        {"type": "input_text", "text": "Read marker.txt."},
                    ],
                }
            ],
        )
        self.assertNotIn("C:\\\\Users", call.text)
        self.assertNotIn("environment_context", call.text)
        self.assertIn("Read marker.txt.", call.text)


class ProjectRouteHTTPTests(unittest.TestCase):
    def setUp(self):
        self.token = secrets.token_urlsafe(32)
        self.server, self.runtime = __import__(
            "windowbridge.api.http", fromlist=["start_native"]
        ).start_native(
            0, self.token, native_timeout=30, lanes=("A",),
            profile=Profile.project_v2(AgentConfig(frozenset({"functions.exec"}))),
        )
        self.runtime.verified_generations = {"A": "fixture_generation"}
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.observations = []
        self.worker_errors = []

    def post(self, body):
        request = Request(
            f"http://127.0.0.1:{self.server.server_port}/v1/responses",
            data=json.dumps(body).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Content-Type": "application/json"},
        )
        with urlopen(request, timeout=10) as response:
            return json.loads(response.read())

    def exchange(self, pool, body, reply):
        future = pool.submit(self.post, body)
        while not future.done():
            work = self.runtime.get_for({"A": "fixture_generation"})
            if work is None:
                if future.done():
                    break
                threading.Event().wait(0.005)
                continue
            call, lane = work
            try:
                from windowbridge.api.project_route import envelope, receipt, resume

                if self.observations:
                    step = len(self.observations)
                    resume(call, ("fixture_handle", 2 * step - 1))
                self.observations.append(envelope(call, call.native_lease.mid))
                self.assertTrue(self.runtime.dispatch(call))
                call.route = (lane, "fixture_generation", call.native_lease.mid)
                child = call.astra_child
                response = receipt(call, json.dumps({
                    "mid": call.native_lease.mid, "alias": child["alias"],
                    "ok": True, "handle": "fixture_handle",
                    "model": child["model"], "reasoning_effort": child["effort"],
                    "reply": reply(call),
                }))
                self.assertTrue(call.finish(200, response))
                self.runtime.acknowledge(call)
            except (AssertionError, KeyError, TypeError, ValueError) as exc:
                self.worker_errors.append(exc)
                call.finish(500, {"error": {"code": "synthetic_failure",
                                            "message": type(exc).__name__}})
                self.runtime.acknowledge(call)
        if self.worker_errors:
            raise self.worker_errors[0]
        return future.result(timeout=10)

    def test_real_client_executes_red_green_build_rounds(self):
        operations = iter((
            {"op": "read", "path": "measure.py"},
            {"op": "read", "path": "test_measure.py"},
            {"op": "check", "name": "python unittest"},
            {"op": "replace", "path": "measure.py", "old": "0 < n <= 8",
             "new": "0 <= n <= 8"},
            {"op": "check", "name": "python unittest"},
        ))

        def reply(call):
            action = next(operations, None)
            if action is None:
                return "Fixed the boundary; the client observed red then green."
            return json.dumps({**action, "step": call.project_route.step})

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "measure.py").write_text(
                "def in_range(n):\n    return 0 < n <= 8\n", encoding="utf-8",
            )
            (root / "test_measure.py").write_text(
                "import unittest\nfrom measure import in_range\n"
                "class Bounds(unittest.TestCase):\n"
                "    def test_boundary(self):\n"
                "        self.assertTrue(in_range(0))\n", encoding="utf-8",
            )
            body = {
                "model": "gpt-6.2-astra", "store": False,
                "prompt_cache_key": "fixture-project", "input": [
                    {"role": "user", "content": "Fix the boundary and run tests."},
                    {"type": "additional_tools", "role": "developer", "tools": TOOLS},
                ],
            }
            exits = []
            with ThreadPoolExecutor(max_workers=1) as pool:
                for _ in range(6):
                    result = self.exchange(pool, body, reply)
                    if result["output"][0]["type"] == "message":
                        break
                    item = result["output"][0]
                    action = operation(item["input"])
                    if action["op"] == "read":
                        output = (root / action["path"]).read_text(encoding="utf-8")
                    elif action["op"] == "replace":
                        target = root / action["path"]
                        text = target.read_text(encoding="utf-8")
                        self.assertEqual(text.count(action["old"]), 1)
                        target.write_text(text.replace(action["old"], action["new"]),
                                          encoding="utf-8")
                        output = "updated"
                    else:
                        check = subprocess.run(
                            ["python", "-B", "-m", "unittest", "-v"],
                            cwd=root, capture_output=True, text=True, timeout=20,
                            check=False,
                        )
                        exits.append(check.returncode)
                        output = check.stdout + check.stderr
                    body["input"].extend([item, {
                        "type": "custom_tool_call_output", "call_id": item["call_id"],
                        "output": output,
                    }])
            self.assertEqual(exits, [1, 0])
            self.assertIn("0 <= n <= 8", (root / "measure.py").read_text(encoding="utf-8"))
            self.assertIn("red then green", result["output"][0]["content"][0]["text"])
            self.assertEqual(len(self.observations), 6)
            self.assertIn('"op": "resume"', self.observations[-1])
            self.assertFalse(self.worker_errors)

    def test_profile_transport_cannot_enable_other_tools(self):
        with self.assertRaises(ValueError):
            Profile.project_v2(AgentConfig(frozenset({"functions.exec", "functions.wait"})))
        self.assertEqual(Profile.from_env({
            "DOTWINDOW_API_CODEX_AGENT": "1",
            "DOTWINDOW_API_CODEX_AGENT_TOOLS": "functions.exec",
            "DOTWINDOW_API_TRANSPORT": "project_v2",
        }).transport, "project_v2")


if __name__ == "__main__":
    unittest.main()
