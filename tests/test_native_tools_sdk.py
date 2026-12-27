"""End-to-end client compatibility, real local HTTP, deterministic *simulated* transport.

Install the project's version-pinned optional openai and openai-agents client
test dependencies to enable. No real API key/site/Windows Dot is used.
"""

import asyncio
import json
import secrets
import tempfile
import threading
import unittest
from pathlib import Path

from windowbridge.api.bridge import complete
from windowbridge.api.tools import MARKER
from windowbridge.responses_api import start

try:
    import agents
    import openai
except ImportError:
    agents = openai = None


F = {
    "type": "function",
    "name": "lookup_color",
    "strict": True,
    "description": "Look up a color.",
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string"}},
        "required": ["name"],
        "additionalProperties": False,
    },
}
CF = {"type": "function", "function": {k: v for k, v in F.items() if k != "type"}}
PALETTE = {"red": "#ff0000", "blue": "#0000ff"}


@unittest.skipUnless(
    agents and openai,
    "requires optional official Agents and OpenAI client test dependencies",
)
class NativeSDKTools(unittest.TestCase):
    def setUp(self):
        agents.set_tracing_disabled(True)
        self.token = secrets.token_urlsafe(32)
        self.tmp = tempfile.TemporaryDirectory(prefix="dw-native-m2-fixture-")
        self.server, self.runtime = start(
            0,
            self.token,
            native=True,
            allowed_functions=("lookup_color",),
            resource_path=Path(self.tmp.name) / "local.sqlite",
        )
        self.base = f"http://127.0.0.1:{self.server.server_port}/v1"
        self.stop = threading.Event()
        self.calls, self.errors = [], []
        self.gen = "synthetic_A"
        self.receipt = None
        self.worker = threading.Thread(target=self.serve, daemon=True)
        self.worker.start()

    def tearDown(self):
        self.stop.set()
        self.worker.join(2)
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()
        self.assertEqual(self.errors, [])

    def serve(self):
        while not self.stop.wait(0.005):
            try:
                pair = self.runtime.get_for({"A": self.gen})
                if not pair:
                    continue
                c, lane = pair
                assert c.matches(lane, self.gen, self.receipt)
                assert self.runtime.dispatch(c)
                c.route = (lane, self.gen, c.native_lease.mid)
                self.runtime.sent(c)
                self.runtime.taken(c)
                self.calls.append(c)
                if len(self.calls) == 1:
                    txt = json.dumps(
                        {
                            "type": MARKER,
                            "request_id": c.id,
                            "calls": [
                                {"name": "lookup_color", "arguments": {"name": color}}
                                for color in ("red", "blue")
                            ],
                        }
                    )
                else:
                    assert all(val in c.text for val in PALETTE.values())
                    txt = "red #ff0000, blue #0000ff"
                c.finish(200, complete(c, txt))
                self.receipt = c.native_lease.mid
                self.runtime.acknowledge_route(lane, self.gen, self.receipt)
            except Exception as exc:  # noqa: BLE001 - surface every fixture thread failure to unittest
                self.errors.append(str(exc) or type(exc).__name__)
                return

    def test_stock_agents_default_full_replay_two_functions(self):
        ran = []

        @agents.function_tool
        def lookup_color(name: str) -> str:
            """Returns a color for this in-memory test palette."""
            ran.append(name)
            return PALETTE[name]

        async def run():
            async with openai.AsyncOpenAI(
                base_url=self.base, api_key=self.token, timeout=4, max_retries=0
            ) as c:
                agent = agents.Agent(
                    name="Palette",
                    instructions="Use the declared fixture.",
                    tools=[lookup_color],
                    model=agents.OpenAIResponsesModel(
                        model="dot-window", openai_client=c
                    ),
                )
                result = await agents.Runner.run(
                    agent,
                    "Look up red and blue.",
                    max_turns=2,
                    run_config=agents.RunConfig(tracing_disabled=True),
                )
                self.assertEqual(result.final_output, "red #ff0000, blue #0000ff")

        asyncio.run(run())
        self.assertCountEqual(ran, ["red", "blue"])
        self.assertEqual(len(self.calls), 2)

    def loop(self, saved):
        with openai.OpenAI(
            base_url=self.base, api_key=self.token, max_retries=0, timeout=4
        ) as client:
            history = [{"role": "user", "content": "Look up red and blue."}]
            r = client.responses.create(
                model="dot-window", tools=[F], input=history, store=saved
            )
            self.assertEqual(r.status, "completed")
            results = []
            for call in reversed(r.output):
                self.assertEqual(call.type, "function_call")
                arg = json.loads(call.arguments)
                results.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": PALETTE[arg["name"]],
                    }
                )
            self.assertEqual(len(results), 2)
            kwargs = (
                {"input": results, "previous_response_id": r.id}
                if saved
                else {"input": [*history, *r.output, *results]}
            )
            r2 = client.responses.create(
                model="dot-window", tools=[F], store=False, **kwargs
            )
            self.assertEqual(r2.output_text, "red #ff0000, blue #0000ff")
            self.assertEqual(len(self.calls), 2)

    def test_stock_responses_full_replay(self):
        self.loop(False)

    def test_stock_responses_previous_id(self):
        self.loop(True)

    def test_stock_chat_full_replay(self):
        with openai.OpenAI(
            base_url=self.base, api_key=self.token, max_retries=0, timeout=4
        ) as c:
            hist = [{"role": "user", "content": "Look up red and blue."}]
            first = c.chat.completions.create(
                model="dot-window", tools=[CF], messages=hist
            )
            self.assertEqual(first.choices[0].finish_reason, "tool_calls")
            hist.append(first.choices[0].message.model_dump(exclude_none=True))
            for action in reversed(first.choices[0].message.tool_calls):
                hist.append(
                    {
                        "role": "tool",
                        "tool_call_id": action.id,
                        "content": PALETTE[
                            json.loads(action.function.arguments)["name"]
                        ],
                    }
                )
            second = c.chat.completions.create(
                model="dot-window", tools=[CF], messages=hist
            )
            self.assertEqual(
                second.choices[0].message.content, "red #ff0000, blue #0000ff"
            )
            self.assertEqual(len(self.calls), 2)


if __name__ == "__main__":
    unittest.main()
