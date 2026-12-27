"""Original pinned Python SDK: background resources, terminal races and receipt cursors."""

import json
import secrets
import tempfile

import openai

from .native_w01_native import native_one, native_start
from .native_w01_offline import ANSWER, MODEL, require


def run():
    require(openai.__version__ == "3.74.1", "expected official Python SDK 3.74.1")
    token = secrets.token_urlsafe(36)
    actual = []
    with tempfile.TemporaryDirectory(prefix="dotwindow-B01-") as tmp:
        server, queue = native_start(token, tmp)
        try:
            with openai.OpenAI(
                api_key=token,
                base_url=f"http://127.0.0.1:{server.server_port}/v1",
                timeout=10,
                max_retries=0,
                http_client=openai.DefaultHttpxClient(trust_env=False),
            ) as c:
                cancelled = c.responses.create(
                    model=MODEL,
                    input="cancel before dispatch",
                    store=True,
                    background=True,
                )
                require(cancelled.status == "queued", "not queued")
                for i in range(2):
                    result = c.responses.cancel(cancelled.id)
                    require(
                        result.status == "cancelled" and result.id == cancelled.id,
                        "wrong cancellation state",
                    )
                require(
                    c.responses.retrieve(cancelled.id).status == "cancelled",
                    "terminal disappeared",
                )
                require(
                    not native_one(queue, ANSWER, actual),
                    "cancelled queued item was dispatched",
                )
                with c.responses.create(
                    model=MODEL,
                    input="read from cursor",
                    store=True,
                    background=True,
                    stream=True,
                ) as stream:
                    created = next(stream)
                    enqueued = next(stream)
                    rid = created.response.id
                    cursor = enqueued.sequence_number
                    require(
                        created.type == "response.created"
                        and enqueued.type == "response.queued",
                        "queued events",
                    )
                    with c.responses.retrieve(
                        rid, stream=True, starting_after=cursor
                    ) as resumed:
                        require(
                            native_one(queue, ANSWER, actual),
                            "expected one synthetic dispatch",
                        )
                        first = [e.model_dump(mode="json") for e in stream]
                        replay = [e.model_dump(mode="json") for e in resumed]
                    require(
                        first == replay and len(first) > 0, "replayed events diverged"
                    )
                    require(
                        [e["sequence_number"] for e in first]
                        == list(range(cursor + 1, cursor + 1 + len(first))),
                        "cursor gaps or duplicate sequence",
                    )
                    require(
                        sum(e["type"] == "response.completed" for e in first) == 1,
                        "wrong terminal count",
                    )
                    require(
                        first[-1]["response"]["status"] == "completed",
                        "wrong canonical status",
                    )
                require(
                    c.responses.cancel(rid).status == "completed",
                    "cancel overwrote a completed resource",
                )
                require(
                    len(actual) == 1 and not native_one(queue, ANSWER, actual),
                    "replay redispatched",
                )
        finally:
            server.shutdown()
            server.server_close()
    print(
        json.dumps(
            {
                "sdk": openai.__version__,
                "backend": "synthetic",
                "cancel_before_dispatch": 0,
                "final": "completed",
                "completed_dispatches": 1,
                "cursor_replay_matches": True,
            }
        )
    )


if __name__ == "__main__":
    run()
