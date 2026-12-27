"""Offline Windows lifecycle/ownership tests, never contact Dot or open live user storage."""

import json
import os
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from windowbridge.api.ledger import Ledger
from windowbridge.api.resources import NativeResources, ResourceError


def ans(uid=None, text="ok"):
    return {
        "id": uid or "resp_" + uuid4().hex,
        "object": "response",
        "status": "completed",
        "output": [
            {
                "id": "msg_" + uuid4().hex,
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [
                    {
                        "type": "output_text",
                        "text": text,
                        "annotations": [],
                        "logprobs": [],
                    }
                ],
            }
        ],
    }


class StatelessTests(unittest.TestCase):
    def test_presentation_probabilities_are_not_inferred(self):
        from windowbridge.responses_codex import messages
        from windowbridge.responses_protocol import Invalid

        for role, typ, logprobs in (
            ("user", "input_text", []),
            ("assistant", "output_text", [{"value": 1}]),
        ):
            with self.assertRaises(Invalid):
                messages(
                    [
                        {
                            "role": role,
                            "content": [
                                {"type": typ, "text": "hi", "logprobs": logprobs}
                            ],
                        },
                        {"role": "user", "content": "now"},
                    ]
                )

    def test_no_ambient_storage(self):
        api = NativeResources()
        owner = api.scope("test-credential")
        ctx, body = api.prepare(
            owner,
            "responses",
            {"input": "hello", "store": False, "metadata": {"a": "b"}},
        )
        self.assertEqual(body, {"input": "hello"})
        res = api.finish(ctx, ans())
        self.assertFalse(res["store"])
        with self.assertRaises(ResourceError) as err:
            api.dispatch(owner, "GET", "/v1/responses/" + res["id"])
        self.assertEqual(err.exception.status, 404)
        with self.assertRaises(ResourceError) as err:
            api.prepare(owner, "responses", {"input": "hello", "store": True})
        self.assertEqual(err.exception.code, "storage_disabled")


@unittest.skipUnless(
    os.name == "nt", "requires Windows user DPAPI; no plaintext fallback"
)
class StoreTests(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.path = Path(self.t.name) / "api.sqlite3"
        self.now = 10000
        self.service()
        self.a = self.api.scope("AAA-fixture")
        self.b = self.api.scope("BBB-fixture")

    def tearDown(self):
        self.api.close()
        self.t.cleanup()

    def service(self):
        self.api = NativeResources(self.path, clock=lambda: self.now, ttl=60)

    def create(self, text="private-canary", **extra):
        ctx, _ = self.api.prepare(
            self.a, "responses", {"input": text, "store": True, **extra}
        )
        return self.api.finish(ctx, ans(), route=("A", 4, uuid4().hex))

    def req(self, method, path, body=None, owner=None):
        status, obj = self.api.dispatch(owner or self.a, method, "/v1/" + path, body)
        self.assertEqual(status, 200)
        return obj

    def code(self, status, op):
        with self.assertRaises(ResourceError) as e:
            op()
        self.assertEqual(e.exception.status, status, e.exception)
        return e.exception.code

    def test_restart_encryption_expiry_and_cross_scope(self):
        obj = self.create(metadata={"who": "meta-canary"})
        rid = obj["id"]
        for f in self.path.parent.iterdir():
            raw = f.read_bytes()
            self.assertNotIn(b"private-canary", raw)
            self.assertNotIn(b"meta-canary", raw)
            self.assertNotIn(b"AAA-fixture", raw)
        self.api.close()
        self.service()
        self.assertEqual(self.req("GET", "responses/" + rid), obj)
        self.assertEqual(
            self.req("GET", "responses/" + rid + "/input_items")["data"][0]["content"][
                0
            ]["text"],
            "private-canary",
        )
        for bad in [self.b, self.api.scope("AAA-fixture", backend="upstream")]:
            self.code(
                404, lambda bad=bad: self.req("GET", "responses/" + rid, owner=bad)
            )
            self.code(
                404, lambda bad=bad: self.req("DELETE", "responses/" + rid, owner=bad)
            )
        self.now += 60
        self.code(404, lambda: self.req("GET", "responses/" + rid))

    def test_default_stateless_and_stable_branch_deletion(self):
        ctx, _ = self.api.prepare(self.a, "responses", {"input": "not-stored"})
        rid = self.api.finish(ctx, ans())["id"]
        self.code(404, lambda: self.req("GET", "responses/" + rid))
        parent = self.create("head", instructions="for-first-only")["id"]
        one = self.create("sibling-one", previous_response_id=parent)["id"]
        two = self.create("sibling-two", previous_response_id=parent)["id"]
        c, req = self.api.prepare(
            self.a, "responses", {"input": "tail", "previous_response_id": two}
        )
        self.assertEqual(c.parent_route[:2], ("A", 4))
        txt = json.dumps(req)
        self.assertIn("head", txt)
        self.assertIn("sibling-two", txt)
        self.assertNotIn("sibling-one", txt)
        self.assertNotIn("for-first-only", txt)
        self.assertEqual(req["input"][-1]["content"], "tail")
        self.assertTrue(self.req("DELETE", "responses/" + parent)["deleted"])
        self.code(
            404,
            lambda: self.api.prepare(
                self.a, "responses", {"input": "x", "previous_response_id": one}
            ),
        )

    def test_store_false_no_record_and_no_incompatible_conversation(self):
        con = self.req("POST", "conversations", {})["id"]
        self.code(
            400,
            lambda: self.api.prepare(
                self.a,
                "responses",
                {"input": "secret", "store": False, "conversation": con},
            ),
        )
        self.code(
            400,
            lambda: self.api.prepare(
                self.a,
                "responses",
                {
                    "input": "secret",
                    "previous_response_id": "resp_1",
                    "conversation": con,
                },
            ),
        )
        ctx, raw = self.api.prepare(
            self.a, "responses", {"input": "secret", "store": False}
        )
        rid = self.api.finish(ctx, ans(text="other-secret"))["id"]
        self.code(404, lambda: self.req("GET", "responses/" + rid))
        self.assertEqual(raw, {"input": "secret"})
        self.assertNotIn(b"secret", self.path.read_bytes())

    def test_conversation_item_crud_paging_revision_and_deletion(self):
        x = self.req("POST", "conversations", {"metadata": {"v": "1"}})
        p = "conversations/" + x["id"]
        self.assertEqual(self.req("GET", p), x)
        self.code(404, lambda: self.req("GET", p, owner=self.b))
        self.assertEqual(
            self.req("POST", p, {"metadata": {"v": "2"}})["metadata"], {"v": "2"}
        )
        views = self.req(
            "POST",
            p + "/items",
            {"items": [{"role": "user", "content": str(i)} for i in range(4)]},
        )["data"]
        self.assertEqual([r["content"][0]["text"] for r in views], list("0123"))
        p1 = self.req("GET", p + "/items?order=asc&limit=2")
        p2 = self.req("GET", p + "/items?order=asc&limit=2&after=" + p1["last_id"])
        self.assertEqual(p1["data"] + p2["data"], views)
        self.assertTrue(p1["has_more"])
        self.assertFalse(p2["has_more"])
        self.code(400, lambda: self.req("GET", p + "/items?after=bad"))
        first = p + "/items/" + views[0]["id"]
        self.assertEqual(self.req("GET", first), views[0])
        self.assertEqual(self.req("DELETE", first)["id"], x["id"])
        self.code(404, lambda: self.req("GET", first))
        ctx, expanded = self.api.prepare(
            self.a,
            "responses",
            {"conversation": x["id"], "input": "last", "store": True},
        )
        self.assertEqual(len(expanded["input"]), 4)
        self.code(409, lambda: self.req("POST", p, {"metadata": {}}))
        self.code(
            409,
            lambda: self.api.prepare(
                self.a, "responses", {"conversation": x["id"], "input": "racing"}
            ),
        )
        r = self.api.finish(ctx, ans(), route=("B", 2, "mid-local"))
        self.assertEqual(len(self.req("GET", p + "/items")["data"]), 5)
        self.assertEqual(r["conversation"], {"id": x["id"]})
        self.assertEqual(self.req("DELETE", p)["object"], "conversation.deleted")
        self.code(404, lambda: self.req("GET", p + "/items"))
        # Deleting the conversation does not delete an independent stored response.
        self.assertEqual(self.req("GET", "responses/" + r["id"])["id"], r["id"])

    def test_response_branch_resolves_only_original_live_conversation_rows(self):
        cid = self.req(
            "POST",
            "conversations",
            {"items": [{"role": "user", "content": "original"}]},
        )["id"]
        first = self.req("GET", "conversations/" + cid + "/items")["first_id"]
        c, _ = self.api.prepare(
            self.a, "responses", {"input": "prompt", "conversation": cid, "store": True}
        )
        rid = self.api.finish(c, ans(text="reply"), route=("A", "generation", "head"))[
            "id"
        ]
        self.req(
            "POST",
            "conversations/" + cid + "/items",
            {"items": [{"role": "user", "content": "too-late"}]},
        )
        _, replay = self.api.prepare(
            self.a, "responses", {"input": "branch", "previous_response_id": rid}
        )
        self.assertIn("original", json.dumps(replay))
        self.assertNotIn("too-late", json.dumps(replay))
        self.req("DELETE", "conversations/" + cid + "/items/" + first)
        self.code(
            409,
            lambda: self.api.prepare(
                self.a, "responses", {"input": "branch", "previous_response_id": rid}
            ),
        )
        self.assertEqual(self.req("GET", "responses/" + rid)["id"], rid)

    def test_abort_releases_and_cannot_unlock_later_lease(self):
        cid = self.req("POST", "conversations")["id"]
        ctx, _ = self.api.prepare(
            self.a, "responses", {"input": "one", "conversation": cid}
        )
        self.api.abort(ctx)
        nxt, _ = self.api.prepare(
            self.a, "responses", {"input": "two", "conversation": cid}
        )
        self.api.abort(ctx)
        self.code(409, lambda: self.req("DELETE", "conversations/" + cid))
        self.api.abort(nxt)
        self.req("DELETE", "conversations/" + cid)

    def test_chat_update_list_messages_scope_delete(self):
        ids = []
        for i in range(3):
            obj = {
                "messages": [
                    {"role": "user", "content": [{"type": "text", "text": "Q"}]}
                ],
                "store": True,
                "metadata": {"ix": str(i)},
            }
            c, _ = self.api.prepare(self.a, "chat", obj)
            uid = "chatcmpl-" + uuid4().hex
            ids.append(uid)
            self.api.finish(
                c,
                {
                    "object": "chat.completion",
                    "id": uid,
                    "model": "dot-window",
                    "choices": [],
                },
            )
        self.assertEqual(self.req("GET", "chat/completions", owner=self.b)["data"], [])
        self.assertEqual(
            self.req("GET", "chat/completions?order=desc&limit=1")["first_id"], ids[-1]
        )
        p = "chat/completions/" + ids[0]
        self.assertEqual(
            self.req("GET", p + "/messages")["data"][0]["content_parts"][0]["text"], "Q"
        )
        self.assertEqual(
            self.req("POST", p, {"metadata": {"q": "z"}})["metadata"], {"q": "z"}
        )
        self.assertEqual(
            self.req("GET", "chat/completions?model=dot-window&metadata%5Bq%5D=z")[
                "last_id"
            ],
            ids[0],
        )
        self.assertTrue(self.req("DELETE", p)["deleted"])
        self.code(404, lambda: self.req("GET", p))

    def test_reject_unowned_db_cross_row_and_caps(self):
        other = Path(self.t.name) / "existing.sqlite3"
        with closing(sqlite3.connect(other)) as db, db:
            db.execute("CREATE TABLE original (data TEXT)")
        self.code(503, lambda: NativeResources(other))
        self.code(
            400,
            lambda: self.req("POST", "conversations", {"items": [{"type": "unknown"}]}),
        )
        self.code(
            413,
            lambda: self.api.prepare(
                self.a, "responses", {"input": "x" * Ledger.MAX_ROW, "store": True}
            ),
        )
        one = self.create("x")["id"]
        two = self.create("y")["id"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE records SET data=(SELECT data FROM records WHERE rid=?) WHERE rid=?",
                (one, two),
            )
        self.code(503, lambda: self.req("GET", "responses/" + two))

    def test_encrypted_quota_upgrade_rollbacks_expiry_and_other_owners(self):
        ledger = self.api.ledger
        with ledger.transaction() as db:
            ledger.put(db, self.a, "fixture", "old", {"value": "before"})
            db.execute("DROP INDEX rec_size")
        ledger = Ledger(self.path, clock=lambda: self.now, ttl=60)
        with ledger.transaction() as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(ledger.get(db, self.a, "fixture", "old"), {"value": "before"})
            ledger.put(db, self.b, "fixture", "second", {"value": "second"})
            ledger.MAX_BYTES = db.execute("SELECT SUM(length(data)) FROM records NOT INDEXED").fetchone()[0]
        # Replacing a same-sized record at the exact cap is allowed.
        with ledger.transaction() as db:
            ledger.put(db, self.a, "fixture", "old", {"value": "edited"}, update=True)
        with self.assertRaises(ResourceError) as full, ledger.transaction() as db:
            ledger.remove(db, self.b, "fixture", "second")
            ledger.put(db, self.a, "fixture", "old", {"value": "larger" * 1000}, update=True)
        self.assertEqual(full.exception.code, "storage_full")
        with ledger.transaction() as db:
            self.assertEqual(ledger.get(db, self.b, "fixture", "second")["value"], "second")
            self.assertEqual(ledger.get(db, self.a, "fixture", "old")["value"], "edited")
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.now += 60
        with ledger.transaction() as db:
            self.assertEqual(ledger.keys(db, self.a, "fixture"), [])
            ledger.put(db, self.b, "fixture", "third", {"value": "third"})
            ledger.MAX_ROWS = 1
            self.assertEqual(self.code(507, lambda: ledger.put(db, self.a, "fixture", "new", {})),
                             "storage_full")

    def test_concurrent_creator_thread_isolation(self):
        output = []

        def work(i):
            r = self.create(str(i))
            output.append(r["id"])

        threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(set(output)), 6)


@unittest.skipUnless(
    os.name == "nt", "requires the supported protected store on Windows"
)
class NativeSDKTests(unittest.TestCase):
    def test_stock_sdk_resource_operations(self):
        try:
            import httpx2
            import openai
        except ImportError:
            self.skipTest(
                "Install the pinned optional OpenAI SDK to run resource HTTP acceptance."
            )
        import secrets

        from windowbridge.api.bridge import complete
        from windowbridge.responses_api import start

        token = secrets.token_urlsafe(40)
        work = []
        errors = []
        running = threading.Event()
        running.set()
        with tempfile.TemporaryDirectory() as tmp:
            server, runtime = start(
                0, token, native=True, resource_path=Path(tmp) / "api.sqlite3"
            )

            def feed():
                try:
                    while running.is_set():
                        entry = runtime.get_for({"A": "synthetic"})
                        if entry is None:
                            threading.Event().wait(0.005)
                            continue
                        call, _lane = entry
                        work.append(call.id)
                        self.assertTrue(runtime.dispatch(call))
                        runtime.sent(call)
                        call.route = ("A", "synthetic", call.native_lease.mid)
                        call.finish(200, complete(call, "fixture-result"))
                        runtime.acknowledge(call)
                except (AssertionError, ValueError, RuntimeError) as e:
                    errors.append(repr(e))

            t = threading.Thread(target=feed, daemon=True)
            t.start()
            try:
                with openai.OpenAI(
                    api_key=token,
                    base_url=f"http://127.0.0.1:{server.server_port}/v1",
                    timeout=4,
                    max_retries=0,
                    http_client=httpx2.Client(trust_env=False),
                ) as cli:
                    c = cli.conversations.create(
                        metadata={"k": "before"},
                        items=[{"role": "user", "content": "synthetic"}],
                    )
                    self.assertEqual(cli.conversations.retrieve(c.id).id, c.id)
                    self.assertEqual(
                        cli.conversations.items.list(c.id).data[0].content[0].text,
                        "synthetic",
                    )
                    new = cli.conversations.items.create(
                        c.id, items=[{"role": "user", "content": "two"}]
                    )
                    row = cli.conversations.items.retrieve(
                        new.data[0].id, conversation_id=c.id
                    )
                    self.assertEqual(row.content[0].text, "two")
                    self.assertEqual(
                        cli.conversations.items.delete(row.id, conversation_id=c.id).id,
                        c.id,
                    )
                    self.assertEqual(
                        cli.conversations.update(
                            c.id, metadata={"k": "after"}
                        ).metadata["k"],
                        "after",
                    )
                    cfirst = cli.responses.create(
                        model="dot-window", input="conv-one", conversation=c.id
                    )
                    cnext = cli.responses.create(
                        model="dot-window", input="conv-two", conversation=c.id
                    )
                    self.assertEqual(cnext.output_text, "fixture-result")
                    self.assertEqual(len(cli.conversations.items.list(c.id).data), 5)
                    with self.assertRaises(openai.NotFoundError):
                        cli.responses.retrieve(cfirst.id)
                    self.assertTrue(cli.conversations.delete(c.id).deleted)
                    r = cli.responses.create(
                        model="dot-window", input="head", store=True
                    )
                    self.assertEqual(
                        cli.responses.retrieve(r.id).output_text, "fixture-result"
                    )
                    self.assertEqual(
                        cli.responses.input_items.list(response_id=r.id)
                        .data[0]
                        .content[0]
                        .text,
                        "head",
                    )
                    step = cli.responses.create(
                        model="dot-window",
                        input="tail",
                        previous_response_id=r.id,
                        store=True,
                    )
                    self.assertEqual(step.previous_response_id, r.id)
                    self.assertEqual(step.output_text, "fixture-result")
                    cli.responses.delete(
                        r.id
                    )  # SDK 3.74.1 returns None; verify the effect.
                    with self.assertRaises(openai.NotFoundError):
                        cli.responses.retrieve(r.id)
                    a = cli.chat.completions.create(
                        model="dot-window",
                        messages=[{"role": "user", "content": "hi"}],
                        store=True,
                    )
                    self.assertEqual(cli.chat.completions.list().data[0].id, a.id)
                    self.assertEqual(cli.chat.completions.retrieve(a.id).id, a.id)
                    self.assertEqual(
                        cli.chat.completions.messages.list(a.id).data[0].content, "hi"
                    )
                    self.assertEqual(
                        cli.chat.completions.update(a.id, metadata={"k": "v"}).metadata[
                            "k"
                        ],
                        "v",
                    )
                    self.assertTrue(cli.chat.completions.delete(a.id).deleted)
                self.assertEqual(len(work), 5)
                self.assertFalse(errors, errors)
            finally:
                running.clear()
                t.join(1)
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
