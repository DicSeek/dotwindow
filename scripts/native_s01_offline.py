"""Offline SDK resource lifecycle acceptance; no Dot, paid route or user account data."""

import json
import secrets
import tempfile
import threading
from contextlib import contextmanager

import openai

from .native_w01_native import native_one, native_start
from .native_w01_offline import ANSWER, MODEL, require


@contextmanager
def service(token, directory):
    server, pending = native_start(token, directory)
    stop = threading.Event()
    issues = []

    def consume():
        try:
            seen = []
            while not stop.is_set():
                if not native_one(pending, ANSWER, seen):
                    stop.wait(0.02)
        except Exception as exc:  # noqa: BLE001 - propagate every background failure to the test runner
            issues.append(type(exc).__name__)

    job = threading.Thread(target=consume, daemon=True)
    job.start()
    try:
        with openai.OpenAI(
            base_url=f"http://127.0.0.1:{server.server_port}/v1",
            api_key=token,
            max_retries=0,
            timeout=8,
            http_client=openai.DefaultHttpxClient(trust_env=False),
        ) as client:
            yield client
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        job.join(3)
        require(not issues and not job.is_alive(), "fixture shut down without error")


def absent(get, *args, **kwargs):
    try:
        get(*args, **kwargs)
    except openai.NotFoundError:
        return
    raise RuntimeError("expected a missing resource")


def run():
    require(openai.__version__ == "3.74.1", "expected pinned Python SDK")
    first, other = secrets.token_urlsafe(36), secrets.token_urlsafe(36)
    text = "offline 🧪"
    with tempfile.TemporaryDirectory(prefix="dotwindow-S01-") as tmp:
        with service(first, tmp) as c:
            # No real token counter or native compactor: do not claim unsupported capabilities.
            absent(c.responses.input_tokens.count, model=MODEL, input=text)
            absent(c.responses.compact, model=MODEL, input=text)
            resp = c.responses.create(model=MODEL, input=text, store=True)
            rid = resp.id
            hidden = c.responses.create(model=MODEL, input=text, store=False).id
            absent(c.responses.retrieve, hidden)
            chat = c.chat.completions.create(
                model=MODEL, messages=[{"role": "user", "content": text}], store=True
            )
            chat_id = chat.id
            conv = c.conversations.create(metadata={"key": "first"})
            cid = conv.id
            require(
                c.conversations.update(cid, metadata={"key": "second"}).metadata
                == {"key": "second"},
                "conv update",
            )
            owner_files = c.files.create(
                file=("fixture.txt", b"offline bytes", "text/plain"),
                purpose="user_data",
            )
            fid = owner_files.id
            item = lambda s: {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": s}],
            }
            items = c.conversations.items.create(cid, items=[item("1"), item("2")]).data
            aid, bid = (i.id for i in items)
            require(aid != bid, "conversation item identity")
        # Valid but DIFFERENT service credential after restart -> not found, not successful lookup.
        with service(other, tmp) as c:
            absent(c.responses.retrieve, rid)
            absent(c.chat.completions.retrieve, chat_id)
            absent(c.conversations.retrieve, cid)
            absent(c.files.retrieve, fid)
        with service(first, tmp) as c:
            require(
                c.responses.retrieve(rid).output_text == ANSWER,
                "saved response across restart",
            )
            rows = c.responses.input_items.list(rid, order="asc", limit=1).data
            require(
                len(rows) == 1 and rows[0].content[0].text == text,
                "response input item",
            )
            require(
                c.chat.completions.retrieve(chat_id).choices[0].message.content
                == ANSWER,
                "saved chat",
            )
            require(
                [x.id for x in c.chat.completions.list()] == [chat_id],
                "saved chat list",
            )
            require(
                c.chat.completions.update(chat_id, metadata={"fixture": "OK"}).metadata
                == {"fixture": "OK"},
                "chat metadata",
            )
            chat_rows = c.chat.completions.messages.list(
                chat_id, order="asc", limit=1
            ).data
            require(
                len(chat_rows) == 1 and chat_rows[0].content == text,
                "chat message page",
            )
            require(
                c.conversations.retrieve(cid).metadata == {"key": "second"},
                "saved conversation",
            )
            require(
                c.conversations.items.retrieve(aid, conversation_id=cid).content[0].text
                == "1",
                "item retrieve",
            )
            require(
                [
                    x.id
                    for x in c.conversations.items.list(
                        cid, after=aid, limit=1, order="asc"
                    ).data
                ]
                == [bid],
                "items after",
            )
            require(
                c.conversations.items.delete(aid, conversation_id=cid).id == cid,
                "item delete",
            )
            absent(c.conversations.items.retrieve, aid, conversation_id=cid)
            require(
                c.files.retrieve(fid).filename == "fixture.txt", "stored file metadata"
            )
            require([f.id for f in c.files.list()] == [fid], "stored file list")
            require(
                c.files.content(fid).read() == b"offline bytes", "stored file bytes"
            )
            require(c.files.delete(fid).deleted is True, "file delete")
            absent(c.files.retrieve, fid)
            c.responses.delete(rid)
            absent(c.responses.retrieve, rid)
            require(c.chat.completions.delete(chat_id).deleted is True, "chat delete")
            absent(c.chat.completions.retrieve, chat_id)
            require(c.conversations.delete(cid).deleted is True, "conversation delete")
            absent(c.conversations.retrieve, cid)
    print(
        json.dumps(
            {
                "SDK": openai.__version__,
                "route": "native",
                "backend": "synthetic",
                "service_instances": 3,
                "reopen_same_files": True,
                "two_principals_isolated": True,
                "families": [
                    "Responses",
                    "Chat Completions",
                    "Conversations/items",
                    "Files",
                ],
            }
        )
    )


if __name__ == "__main__":
    run()
