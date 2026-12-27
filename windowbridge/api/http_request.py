"""HTTP message framing and bounded request-body reads for the native gateway."""

import json
import re
import time
from uuid import uuid4

from ..responses_api import error
from ..responses_protocol import Invalid, loads

_CHUNK_SIZE_LINE = re.compile(rb"[0-9A-Fa-f]{1,8}(?:[ \t]*;[^\r\n]{0,128})?")
_MAX_CHUNKS = 8192
_MAX_TRAILERS = 16


def json_error(code, description, param=None):
    obj = error(code, description)
    obj["error"]["param"] = param
    return obj


class HttpMessages:
    """Shared by all routes. The gateway supplies require() and the server."""

    def _reset_request_state(self):
        self.request_id = "req_" + uuid4().hex
        self.client_id = None
        self._official = False
        self._official_upstream_id = None
        self._admitted_native = False
        self._no_retry = False
        self._cache_hint = False
        self._harness_chat = False
        self._ignored_hints = ""
        self._compat_ignored = ""
        self._codex_text = False
        self._codex_functions = False
        self._codex_agent = False
        self._desktop_images = False
        self._agent_budget_hint = False
        self._usage_estimated = False
        self._streaming_header = None
        self._local_compact = False
        self._body_size = 0
        self._key_src = "none"
        self._dup_detail = None
        self._dup_branch = "derived"

    def setup(self):
        self.request.settimeout(4)
        self._reset_request_state()
        super().setup()

    def handle_expect_100(self):
        self._reset_request_state()
        try:
            self.require()
        except Invalid as exc:
            self.write(exc.status, json_error(exc.code, str(exc), getattr(exc, "param", None)))
            return False
        self.send_response_only(100)
        super().end_headers()
        return True

    def log_message(self, *_args):
        pass

    def end_headers(self):
        upstream_id = getattr(self, "_official_upstream_id", None)
        if upstream_id:
            self.send_header("x-request-id", upstream_id)
            self.send_header("x-dotwindow-request-id", self.request_id)
        else:
            self.send_header("x-request-id", self.request_id)
        if getattr(self, "_official", False) or getattr(self, "_admitted_native", False):
            # Once a generation can have left the gateway, a new attempt
            # without a stable key cannot safely recreate the request.
            self.send_header("x-should-retry", "false")
            self.send_header(
                "X-DotWindow-Backend", "official" if getattr(self, "_official", False) else "dot"
            )
        elif getattr(self, "_no_retry", False):
            self.send_header("x-should-retry", "false")
        if getattr(self, "_cache_hint", False):
            self.send_header("X-DotWindow-Prompt-Cache", "unsupported")
        if getattr(self, "_harness_chat", False):
            self.send_header("X-DotWindow-Compatibility", "harness-chat-only")
            if self._ignored_hints:
                self.send_header("X-DotWindow-Ignored-Parameters", self._ignored_hints)
        elif getattr(self, "_compat_ignored", ""):
            self.send_header("X-DotWindow-Ignored-Parameters", self._compat_ignored)
        if getattr(self, "_codex_text", False):
            self.send_header("X-DotWindow-Compatibility", "codex-text-only")
        if getattr(self, "_codex_functions", False):
            self.send_header("X-DotWindow-Compatibility", "codex-allowlisted-functions")
        if getattr(self, "_codex_agent", False):
            self.send_header("X-DotWindow-Compatibility", "codex-agent-preview")
            self.send_header(
                "X-DotWindow-Streaming",
                self._streaming_header or "buffered",
            )
            self.send_header(
                "X-DotWindow-Usage",
                "estimated" if getattr(self, "_usage_estimated", False) else "unavailable",
            )
            if getattr(self, "_desktop_images", False):
                self.send_header("X-DotWindow-Image-Detail", "hint-only; normalized-jpeg")
            if getattr(self, "_agent_budget_hint", False):
                self.send_header("X-DotWindow-Output-Budget", "hint-only")
        else:
            if getattr(self, "_streaming_header", None):
                self.send_header("X-DotWindow-Streaming", self._streaming_header)
            if getattr(self, "_usage_estimated", False):
                self.send_header("X-DotWindow-Usage", "estimated")
        if getattr(self, "_local_compact", False):
            self.send_header("X-DotWindow-Compaction", "local-plaintext-summary")
        if self.client_id:
            self.send_header("X-Client-Request-Id", self.client_id)
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def write(self, status, obj, extra_headers=None):
        binary = isinstance(obj, bytes)
        data = (
            obj
            if binary
            else json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
        )
        self.send_response(status)
        has_ct = bool(extra_headers and any(k.lower() == "content-type" for k in extra_headers))
        if not has_ct:
            self.send_header("Content-Type", "application/octet-stream" if binary else "application/json")
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(data)

    def _read_exact(self, n, end):
        out = bytearray()
        while len(out) < n:
            left = end - time.monotonic()
            if left <= 0:
                self.close_connection = True
                raise Invalid("Body read deadline expired.", "request_timeout", 408)
            self.connection.settimeout(min(left, 4))
            block = self.rfile.read1(min(n - len(out), 65536))
            if not block:
                self.close_connection = True
                raise Invalid("Incomplete request body.", "invalid_body")
            out.extend(block)
        return bytes(out)

    def _read_chunk_line(self, end, max_len=256):
        buf = bytearray()
        while True:
            left = end - time.monotonic()
            if left <= 0:
                self.close_connection = True
                raise Invalid("Body read deadline expired.", "request_timeout", 408)
            self.connection.settimeout(min(left, 4))
            ch = self.rfile.read(1)
            if not ch:
                self.close_connection = True
                raise Invalid("Incomplete chunked request body.", "invalid_body")
            buf.extend(ch)
            if len(buf) > max_len:
                self.close_connection = True
                raise Invalid("Chunk framing line exceeds limit.", "invalid_body")
            if buf.endswith(b"\r\n"):
                return bytes(buf[:-2])

    def _read_chunked(self, limit):
        end = time.monotonic() + 5
        data = bytearray()
        chunks = 0
        while True:
            line = self._read_chunk_line(end)
            if not _CHUNK_SIZE_LINE.fullmatch(line):
                self.close_connection = True
                raise Invalid("Malformed chunked transfer encoding.", "invalid_body")
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size == 0:
                for _ in range(_MAX_TRAILERS + 1):
                    trailer = self._read_chunk_line(end)
                    if trailer == b"":
                        break
                else:
                    self.close_connection = True
                    raise Invalid("Too many chunked trailers.", "invalid_body")
                break
            chunks += 1
            if chunks > _MAX_CHUNKS:
                self.close_connection = True
                raise Invalid("Too many chunks in request body.", "invalid_body")
            if len(data) + size > limit:
                self.close_connection = True
                raise Invalid("Request body exceeds the configured byte limit.", "request_too_large", 413)
            data.extend(self._read_exact(size, end))
            crlf = self._read_exact(2, end)
            if crlf != b"\r\n":
                self.close_connection = True
                raise Invalid("Malformed chunk terminator.", "invalid_body")
        self.connection.settimeout(4)
        return bytes(data)

    def read_body(self, limit, raw=False):
        lengths = self.headers.get_all("Content-Length") or []
        tes = self.headers.get_all("Transfer-Encoding") or []
        if lengths and tes:
            self.close_connection = True
            raise Invalid(
                "Conflicting Content-Length and Transfer-Encoding headers.",
                "invalid_body",
            )
        if tes:
            if len(tes) != 1 or tes[0].strip().lower() != "chunked":
                self.close_connection = True
                raise Invalid("Only Transfer-Encoding: chunked is supported.", "invalid_body")
            media = self.headers.get_all("Content-Type") or []
            if media and (
                len(media) != 1
                or (
                    not raw
                    and media[0].lower() not in ("application/json", "application/json; charset=utf-8")
                )
            ):
                self.close_connection = True
                raise Invalid("Expected the documented content type.", "unsupported_media_type", 415)
            payload = self._read_chunked(limit)
            self._body_size = len(payload)
            if not payload:
                return {} if not raw else b""
            if len(media) != 1 or (
                not raw and media[0].lower() not in ("application/json", "application/json; charset=utf-8")
            ):
                raise Invalid("Expected the documented content type.", "unsupported_media_type", 415)
            return payload if raw else loads(payload.decode("utf-8"))
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0]):
            raise Invalid("One bounded Content-Length is required.", "invalid_body")
        n = int(lengths[0])
        if n > limit:
            self.close_connection = True
            raise Invalid("Request body exceeds the configured byte limit.", "request_too_large", 413)
        self._body_size = n
        if not n:
            return {} if not raw else b""
        media = self.headers.get_all("Content-Type") or []
        if len(media) != 1 or (
            not raw and media[0].lower() not in ("application/json", "application/json; charset=utf-8")
        ):
            self.close_connection = True
            raise Invalid("Expected the documented content type.", "unsupported_media_type", 415)
        end = time.monotonic() + 5
        payload = self._read_exact(n, end)
        self.connection.settimeout(4)
        return payload if raw else loads(payload.decode("utf-8"))
