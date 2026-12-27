"""Owner-enabled local credential for exactly one optional, potentially paid route.

No official network operation occurs on import, configuration, or a Dot request.
"""

import hmac
import http.client
import re
import threading
import time

from .official import FULL_LIMIT, GENERATIONS, LIMIT, OfficialRoute, OfficialRouteError

MAX_RESULT = 16 * 1024 * 1024
FULL_MAX_RESULT = 32 * 1024 * 1024
_FULL_ALLOWED_MEDIA_PREFIXES = ("audio/", "image/")
_FULL_ALLOWED_MEDIA_TYPES = frozenset({
    "application/json",
    "text/event-stream",
    "application/octet-stream",
    "text/plain",
    "application/jsonl",
    "application/x-ndjson",
})


class OfficialAccess:
    def __init__(
        self,
        *,
        dot_token,
        local_token,
        official_key,
        allowed_models,
        connect=None,
        full_passthrough=False,
    ):
        if (
            not isinstance(dot_token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", dot_token)
            or not isinstance(local_token, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", local_token)
            or len({dot_token, local_token, official_key}) != 3
        ):
            raise OfficialRouteError(
                "Use distinct local Dot, local official-route and upstream credentials."
            )
        self._dot = dot_token.encode()
        self._local = ("Bearer " + local_token).encode()
        self._budget = threading.BoundedSemaphore(2)
        self.route = OfficialRoute(
            enabled=True,
            official_key=official_key,
            allowed_models=allowed_models,
            connect=connect,
            full_passthrough=full_passthrough,
        )
        self.full_passthrough = self.route.full_passthrough

    @classmethod
    def from_env(cls, env, dot_token):
        flag = env.get("DOTWINDOW_API_OFFICIAL", "0")
        if flag == "0":
            return None
        if flag != "1":
            raise OfficialRouteError("DOTWINDOW_API_OFFICIAL must be 0 or 1.")
        full_flag = env.get("DOTWINDOW_OFFICIAL_FULL", "0")
        if full_flag not in ("0", "1"):
            raise OfficialRouteError("DOTWINDOW_OFFICIAL_FULL must be 0 or 1.")
        return cls(
            dot_token=dot_token,
            local_token=env.get("DOTWINDOW_OFFICIAL_LOCAL_TOKEN"),
            official_key=env.get("DOTWINDOW_OFFICIAL_API_KEY"),
            allowed_models=tuple(
                x.strip()
                for x in env.get("DOTWINDOW_OFFICIAL_MODELS", "").split(",")
                if x.strip()
            ),
            full_passthrough=(full_flag == "1"),
        )

    def bound_to(self, dot_token):
        return hmac.compare_digest(self._dot, dot_token.encode())

    def matches(self, authorization):
        return bool(
            isinstance(authorization, str)
            and hmac.compare_digest(self._local, authorization.encode())
        )

    def _allowed_response_media(self, content_type):
        if content_type in {"application/json", "text/event-stream"}:
            return True
        if not self.full_passthrough:
            return False
        if content_type in _FULL_ALLOWED_MEDIA_TYPES:
            return True
        return any(content_type.startswith(p) for p in _FULL_ALLOWED_MEDIA_PREFIXES)

    def handle(self, h, method, path, query):
        if self.full_passthrough:
            self._handle_full(h, method, path, query)
            return
        if method != "POST" or path not in GENERATIONS or query:
            raise OfficialRouteError(
                "Only stateless generation POSTs are enabled for this route.",
                "not_found",
                404,
            )
        if h.headers.get("Content-Type", "").lower() not in (
            "application/json",
            "application/json; charset=utf-8",
        ):
            raise OfficialRouteError(
                "Expected application/json.", "unsupported_media_type", 415
            )
        if not self._budget.acquire(blocking=False):
            raise OfficialRouteError(
                "Official-route concurrency limit reached.", "busy", 429
            )
        started = False
        try:
            raw = h.read_body(LIMIT, raw=True)
            if not raw:
                raise OfficialRouteError("Empty request body.")
            with self.route.create(path=path, request_body=raw) as (
                status,
                headers,
                upstream,
            ):
                content_type = (
                    headers.get("content-type", "").split(";", 1)[0].strip().lower()
                )
                if not self._allowed_response_media(content_type):
                    raise OfficialRouteError(
                        "Unsupported upstream response media type.",
                        "upstream_protocol_error",
                        502,
                    )
                # Distinguish upstream request identity from the local attempt ID; do not expose any token.
                h._official_upstream_id = headers.get("x-request-id")
                h.send_response(status)
                for name, value in headers.items():
                    if name != "x-request-id":
                        h.send_header(name, value)
                h.send_header("Connection", "close")
                h.close_connection = True
                started = True
                h.end_headers()
                deadline = time.monotonic() + 120
                count = 0
                while time.monotonic() < deadline:
                    block = upstream.read1(65536)
                    if not block:
                        break
                    count += len(block)
                    if count > MAX_RESULT:
                        break  # close incomplete stream; do not synthesize a successful terminal
                    h.wfile.write(block)
                    h.wfile.flush()
        except (http.client.HTTPException, OSError) as e:
            if not started:
                raise OfficialRouteError(
                    "Official API transport failed; request outcome may be unknown. No retry.",
                    "upstream_unavailable",
                    502,
                ) from e
        finally:
            self._budget.release()

    def _handle_full(self, h, method, path, query):
        if method not in ("GET", "POST", "DELETE"):
            raise OfficialRouteError(
                "HTTP method is not allowed on official route.",
                "method_not_allowed",
                405,
            )
        keys = h.headers.get_all("Idempotency-Key") or []
        if len(keys) > 1:
            raise OfficialRouteError("Duplicate Idempotency-Key.")
        idem_key = keys[0] if keys else None
        if not self._budget.acquire(blocking=False):
            raise OfficialRouteError(
                "Official-route concurrency limit reached.", "busy", 429
            )
        started = False
        try:
            if method == "POST":
                has_len = bool(h.headers.get_all("Content-Length"))
                has_te = bool(h.headers.get_all("Transfer-Encoding"))
                raw = h.read_body(FULL_LIMIT, raw=True) if (has_len or has_te) else b""
            else:
                if (
                    h.headers.get("Content-Length", "0") != "0"
                    or "Transfer-Encoding" in h.headers
                ):
                    raise OfficialRouteError("No body is allowed on this operation.")
                raw = b""
            with self.route.forward(
                method=method,
                path=path,
                query=query,
                request_body=raw,
                content_type=h.headers.get("Content-Type"),
                idempotency_key=idem_key,
            ) as (status, headers, upstream):
                content_type = (
                    headers.get("content-type", "").split(";", 1)[0].strip().lower()
                )
                if content_type and not self._allowed_response_media(content_type):
                    raise OfficialRouteError(
                        "Unsupported upstream response media type.",
                        "upstream_protocol_error",
                        502,
                    )
                h._official_upstream_id = headers.get("x-request-id")
                h.send_response(status)
                for name, value in headers.items():
                    if name != "x-request-id":
                        h.send_header(name, value)
                h.send_header("X-DotWindow-Official-Mode", "full-passthrough")
                h.send_header("Connection", "close")
                h.close_connection = True
                started = True
                h.end_headers()
                deadline = time.monotonic() + 300
                count = 0
                while time.monotonic() < deadline:
                    block = upstream.read1(65536)
                    if not block:
                        break
                    count += len(block)
                    if count > FULL_MAX_RESULT:
                        break
                    h.wfile.write(block)
                    h.wfile.flush()
        except (http.client.HTTPException, OSError) as e:
            if not started:
                raise OfficialRouteError(
                    "Official API transport failed; request outcome may be unknown. No retry.",
                    "upstream_unavailable",
                    502,
                ) from e
        finally:
            self._budget.release()
