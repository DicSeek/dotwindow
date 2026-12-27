"""M6 synthetic upstream coverage. All network sockets are local HTTP test listeners only."""

import http.client
import io
import json
import secrets
import unittest

from windowbridge.api.official import OfficialRoute, OfficialRouteError
from windowbridge.api.official_gateway import OfficialAccess


class FakeResponse(io.BytesIO):
    def __init__(self, owner):
        super().__init__(owner.content)
        self.status = owner.status
        self.mime = owner.mime

    def getheaders(self):
        return [
            ("X-Request-ID", "synthetic-upstream"),
            ("Content-Type", self.mime),
            ("Set-Cookie", "not-for-client"),
            ("Location", "https://invalid.example"),
        ]


class FakeConnection:
    def __init__(self, test, host, port, timeout):
        self.test = test
        self.test.connects.append((host, port, timeout))

    def request(self, *args):
        self.test.outbound.append(args)

    def getresponse(self):
        return FakeResponse(self.test)

    def close(self):
        self.test.closed += 1


class OfficialRouteTests(unittest.TestCase):
    def setUp(self):
        self.status = 429
        self.content = b'{"error":{"message":"synthetic"}}'
        self.mime = "application/json"
        self.closed = 0
        self.connects = []
        self.outbound = []
        self.model = "official-fixture"
        self.dot = secrets.token_urlsafe(36)
        self.local = secrets.token_urlsafe(36)
        self.official = "sk-" + secrets.token_urlsafe(36)

    def opts(self):
        return {
            "official_key": self.official,
            "allowed_models": (self.model,),
            "connect": lambda *a, **kw: FakeConnection(self, *a, **kw),
        }

    def route(self, **kw):
        return OfficialRoute(**({"enabled": True} | self.opts() | kw))

    def payload(self, **over):
        return json.dumps(
            {
                "model": self.model,
                "store": False,
                "input": "fixture",
                "max_output_tokens": 128,
            }
            | over
        ).encode()

    def test_requires_explicit_opt_in_dedicated_key_and_distinct_models(self):
        for kwargs in (
            {"enabled": False},
            {"official_key": "not-an-api-key"},
            {"allowed_models": ["dot-window"]},
            {"allowed_models": []},
            {"allowed_models": "wrong-type"},
        ):
            with self.assertRaises(OfficialRouteError):
                self.route(**kwargs)
        for tokens in (
            {"local_token": self.dot},
            {"official_key": self.local},
            {"official_key": self.dot},
        ):
            with self.assertRaises(OfficialRouteError):
                OfficialAccess(
                    **(
                        {"dot_token": self.dot, "local_token": self.local}
                        | self.opts()
                        | tokens
                    )
                )
        self.assertIsNone(
            OfficialAccess.from_env(
                {"DOTWINDOW_OFFICIAL_API_KEY": self.official}, self.dot
            )
        )
        self.assertFalse(self.connects)

    def test_rejects_state_hosted_tools_remote_nested_attachments_and_ambiguous_fields(
        self,
    ):
        forbidden = [
            ("/v1/models", self.payload()),
            ("/v1/responses", b'{"model":"official-fixture","input":"hi"}'),
            (
                "/v1/responses",
                b'{"model":"official-fixture","store":false,"store":true}',
            ),
            ("/v1/responses", self.payload(model="dot-window")),
            ("/v1/responses", self.payload(background=True)),
            ("/v1/responses", self.payload(previous_response_id="resp_unknown")),
            ("/v1/responses", self.payload(tools=[{"type": "web_search"}])),
            (
                "/v1/responses",
                self.payload(input=[{"type": "item_reference", "id": "id"}]),
            ),
            (
                "/v1/responses",
                self.payload(
                    input=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_image",
                                    "image_url": "https://example.invalid",
                                }
                            ],
                        }
                    ]
                ),
            ),
            (
                "/v1/chat/completions",
                b'{"model":"official-fixture","store":false,"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://example.invalid"}}]}]}',
            ),
            (
                "/v1/responses",
                self.payload(
                    input=[
                        {
                            "role": "user",
                            "content": [
                                {"type": "input_text", "text": "x", "file_id": "fid"}
                            ],
                        }
                    ]
                ),
            ),
            ("/v1/responses", self.payload(temperature=float("nan"))),
        ]
        route = self.route()
        for path, request in forbidden:
            with (
                self.subTest(path=path, data=request),
                self.assertRaises(OfficialRouteError),
                route.create(path=path, request_body=request),
            ):
                self.fail("unexpected forwarding")
        self.assertFalse(self.connects)

    def test_enforces_bounded_cost_before_connecting(self):
        from windowbridge.api.official import LIMIT, MAX_OUTPUT_TOKENS

        route = self.route()
        no_budget = b'{"store":false,"model":"official-fixture","input":"hi"}'
        for request in (
            no_budget,
            self.payload(max_output_tokens=True),
            self.payload(max_output_tokens=0),
            self.payload(max_output_tokens=MAX_OUTPUT_TOKENS + 1),
            self.payload(input="x" * LIMIT),
        ):
            with (
                self.assertRaises(OfficialRouteError),
                route.create(path="/v1/responses", request_body=request),
            ):
                self.fail("must reject excessive or missing cost bounds")
        self.assertEqual(self.connects, [])
        with route.create(
            path="/v1/responses",
            request_body=self.payload(max_output_tokens=MAX_OUTPUT_TOKENS),
        ):
            pass
        self.assertEqual(len(self.connects), 1)

    def test_preserves_upstream_status_bytes_filters_headers_and_closes(self):
        body = self.payload()
        with self.route().create(path="/v1/responses", request_body=body) as (
            status,
            headers,
            stream,
        ):
            self.assertEqual(status, 429)
            self.assertEqual(
                headers,
                {
                    "x-request-id": "synthetic-upstream",
                    "content-type": "application/json",
                },
            )
            self.assertEqual(stream.read(), self.content)
        self.assertEqual(self.connects, [("api.openai.com", 443, 30)])
        self.assertEqual(self.outbound[0][:3], ("POST", "/v1/responses", body))
        self.assertEqual(self.closed, 1)

    def test_redirect_fails_without_retry(self):
        self.status = 307
        with (
            self.assertRaises(OfficialRouteError),
            self.route().create(path="/v1/responses", request_body=self.payload()),
        ):
            self.fail("must not follow redirect")
        self.assertEqual(self.closed, 1)
        self.assertEqual(len(self.outbound), 1)

    def test_loopback_route_is_private_disjoint_and_does_not_touch_dot(self):
        from windowbridge.responses_api import start

        route = OfficialAccess(
            dot_token=self.dot, local_token=self.local, **self.opts()
        )
        server, runtime = start(0, self.dot, native=True, official_access=route)

        def req(key, method, path, body=None):
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            try:
                c.request(
                    method,
                    path,
                    body,
                    {
                        "Authorization": "Bearer " + key,
                        "Content-Type": "application/json",
                        "X-Client-Request-Id": "client-trace-not-forwarded",
                        "Cookie": "not-forwarded",
                    },
                )
                with c.getresponse() as r:
                    return (
                        r.status,
                        {k.lower(): v for k, v in r.getheaders()},
                        r.read(),
                    )
            finally:
                c.close()

        try:
            self.assertEqual(req(self.local, "GET", "/v1/models")[0], 404)
            self.assertEqual(req(self.local, "GET", "/v1/responses/resp_abc")[0], 404)
            self.assertEqual(
                req(
                    self.local,
                    "POST",
                    "/v1/responses",
                    self.payload(model="dot-window"),
                )[0],
                400,
            )
            self.assertEqual(
                req(self.dot, "POST", "/v1/responses", self.payload())[0], 400
            )
            self.assertEqual(
                req(self.official, "POST", "/v1/responses", self.payload())[0], 401
            )
            self.assertFalse(self.outbound)
            self.status = 200
            self.mime = "text/event-stream"
            self.content = (
                b'event: response.completed\ndata: {"type":"response.completed"}\n\n'
            )
            ok, h, b = req(
                self.local, "POST", "/v1/responses", self.payload(stream=True)
            )
            self.assertEqual(
                (ok, h["x-dotwindow-backend"], b), (200, "official", self.content)
            )
            self.assertEqual(h["x-request-id"], "synthetic-upstream")
            self.assertNotEqual(h["x-dotwindow-request-id"], h["x-request-id"])
            self.assertNotIn("set-cookie", h)
            self.assertEqual(len(self.outbound), 1)
            self.assertEqual(
                self.outbound[0][3]["Authorization"], "Bearer " + self.official
            )
            self.assertNotIn("Cookie", self.outbound[0][3])
            self.assertNotIn("X-Client-Request-Id", self.outbound[0][3])
            self.assertIsNone(runtime.get_for({"A": "test-generation"}))
            self.mime = "application/json"
            self.status = 429
            self.content = b'{"error":{"message":"synthetic"}}'
            chat = {
                "model": self.model,
                "store": False,
                "messages": [{"role": "user", "content": "hi"}],
                "max_completion_tokens": 32,
            }
            status, h, b = req(
                self.local, "POST", "/v1/chat/completions", json.dumps(chat).encode()
            )
            self.assertEqual((status, b), (429, self.content))
            self.assertEqual(h["x-should-retry"], "false")
            self.assertEqual(len(self.outbound), 2)
            self.status = 302
            status, h, _ = req(self.local, "POST", "/v1/responses", self.payload())
            self.assertEqual(status, 502)
            self.assertNotIn("location", h)
            self.assertEqual(len(self.outbound), 3)
        finally:
            server.shutdown()
            server.server_close()
