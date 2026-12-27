"""Optional upstream API adapter: stateless text generation only, never a Dot fallback."""

from __future__ import annotations

import http.client
import json
import math
import re
from contextlib import contextmanager

HOST = "api.openai.com"
LIMIT = 128 * 1024  # Paid route only; independent from local Dot capacity.
FULL_LIMIT = 25 * 1024 * 1024  # Bounded cap for opt-in full official passthrough.
MAX_OUTPUT_TOKENS = 4096
MODEL = re.compile(r"[a-zA-Z0-9_.-]{1,128}", re.ASCII)
GENERATIONS = frozenset({"/v1/responses", "/v1/chat/completions"})
_SEG = r"[A-Za-z0-9_.:-]{1,128}"
_FULL_ROUTES = (
    (re.compile(r"^/v1/responses$", re.ASCII), frozenset({"POST"})),
    (re.compile(r"^/v1/responses/(?:input_tokens|compact)$", re.ASCII), frozenset({"POST"})),
    (re.compile(rf"^/v1/responses/{_SEG}$", re.ASCII), frozenset({"GET", "DELETE"})),
    (re.compile(rf"^/v1/responses/{_SEG}/cancel$", re.ASCII), frozenset({"POST"})),
    (re.compile(rf"^/v1/responses/{_SEG}/input_items$", re.ASCII), frozenset({"GET"})),
    (re.compile(r"^/v1/chat/completions$", re.ASCII), frozenset({"GET", "POST"})),
    (re.compile(rf"^/v1/chat/completions/{_SEG}$", re.ASCII), frozenset({"GET", "POST", "DELETE"})),
    (re.compile(rf"^/v1/chat/completions/{_SEG}/messages$", re.ASCII), frozenset({"GET"})),
    (re.compile(r"^/v1/models$", re.ASCII), frozenset({"GET"})),
    (re.compile(rf"^/v1/models/{_SEG}$", re.ASCII), frozenset({"GET", "DELETE"})),
    (re.compile(r"^/v1/conversations$", re.ASCII), frozenset({"POST"})),
    (re.compile(rf"^/v1/conversations/{_SEG}$", re.ASCII), frozenset({"GET", "POST", "DELETE"})),
    (re.compile(rf"^/v1/conversations/{_SEG}/items$", re.ASCII), frozenset({"GET", "POST"})),
    (re.compile(rf"^/v1/conversations/{_SEG}/items/{_SEG}$", re.ASCII), frozenset({"GET", "DELETE"})),
    (re.compile(r"^/v1/files$", re.ASCII), frozenset({"GET", "POST"})),
    (re.compile(rf"^/v1/files/{_SEG}$", re.ASCII), frozenset({"GET", "DELETE"})),
    (re.compile(rf"^/v1/files/{_SEG}/content$", re.ASCII), frozenset({"GET"})),
    (re.compile(r"^/v1/embeddings$", re.ASCII), frozenset({"POST"})),
    (re.compile(r"^/v1/moderations$", re.ASCII), frozenset({"POST"})),
    (re.compile(r"^/v1/images/(?:generations|edits|variations)$", re.ASCII), frozenset({"POST"})),
    (re.compile(r"^/v1/audio/(?:speech|transcriptions|translations)$", re.ASCII), frozenset({"POST"})),
)
_FULL_JSON_MODEL_REQUIRED = frozenset({
    "/v1/responses",
    "/v1/chat/completions",
    "/v1/embeddings",
})
_IDEM_KEY = re.compile(r"[A-Za-z0-9_.:-]{1,128}", re.ASCII)
_SAFE_CT = re.compile(
    r"^(?:application/json(?:\s*;\s*charset=utf-8)?|"
    r"multipart/form-data\s*;\s*boundary=[A-Za-z0-9'()+_,./:=?-]{1,128})$",
    re.ASCII | re.IGNORECASE,
)
_FORWARDED = frozenset(
    {
        "content-type",
        "x-request-id",
        "retry-after",
        "openai-processing-ms",
        "openai-version",
        "openai-model",
        "x-ratelimit-limit-requests",
        "x-ratelimit-remaining-requests",
        "x-ratelimit-reset-requests",
        "x-ratelimit-limit-tokens",
        "x-ratelimit-remaining-tokens",
        "x-ratelimit-reset-tokens",
    }
)


class OfficialRouteError(ValueError):
    def __init__(self, message, code="unsupported_official_request", status=400):
        super().__init__(message)
        self.code, self.status = code, status
        self.param = None


def _require(cond, message):
    if not cond:
        raise OfficialRouteError(message)


def _validate(path, obj, models):
    """Restricted allowlist, not a proxy for arbitrary fields, URLs, resources, tools or uploads."""
    _require(
        path in GENERATIONS and isinstance(obj, dict),
        "Unsupported official endpoint or request.",
    )
    responses = path == "/v1/responses"
    model = obj.get("model")
    _require(
        isinstance(model, str) and model in models,
        "Model not enabled for this official credential.",
    )
    _require(obj.get("store") is False, "Official route requires explicit store:false.")
    _require(
        obj.get("background", False) is False,
        "Official route does not allow background jobs.",
    )
    common = {"model", "store", "stream", "temperature", "top_p"}
    extra = (
        {"input", "instructions", "max_output_tokens", "background"}
        if responses
        else {"messages", "max_completion_tokens"}
    )
    _require(
        not obj.keys() - (common | extra),
        "Only stateless plain text generation fields are enabled.",
    )
    _require(type(obj.get("stream", False)) is bool, "Invalid stream flag.")
    if "instructions" in obj:
        _require(
            isinstance(obj["instructions"], str),
            "Only plain text instructions are supported.",
        )
    for k, upper in (("temperature", 2), ("top_p", 1)):
        if k in obj:
            n = obj[k]
            _require(
                type(n) in (float, int) and 0 <= n <= upper and math.isfinite(n),
                "Invalid sampling value.",
            )
    budget_name = "max_output_tokens" if responses else "max_completion_tokens"
    budget = obj.get(budget_name)
    _require(
        type(budget) is int and 1 <= budget <= MAX_OUTPUT_TOKENS,
        f"Explicit {budget_name} from 1 through {MAX_OUTPUT_TOKENS} is required.",
    )
    value = obj.get("input" if responses else "messages")
    if responses and isinstance(value, str):
        return
    _require(
        isinstance(value, list) and 0 < len(value) <= 256,
        "Expected a bounded list of text messages.",
    )
    for m in value:
        _require(
            isinstance(m, dict)
            and not m.keys()
            - ({"type", "role", "content"} if responses else {"role", "content"})
            and m.get("type", "message") == "message"
            and m.get("role") in ("user", "assistant", "system", "developer"),
            "Only plain text messages are supported on this route.",
        )
        c = m.get("content")
        if isinstance(c, str):
            continue
        _require(
            isinstance(c, list) and 0 < len(c) <= 128,
            "Expected bounded text message parts.",
        )
        kinds = (
            ("input_text", "output_text")
            if responses and m["role"] == "assistant"
            else (("input_text",) if responses else ("text",))
        )
        for part in c:
            _require(
                isinstance(part, dict)
                and part.keys() == {"type", "text"}
                and part.get("type") in kinds
                and isinstance(part.get("text"), str),
                "No files, images, remote references or executable items are supported on this route.",
            )


def _validate_full_target(method, path, query):
    if (
        not isinstance(method, str)
        or not isinstance(path, str)
        or not isinstance(query, str)
        or len(path) > 512
        or len(query) > 2048
        or ".." in path.split("/")
        or "//" in path
        or not path.isascii()
        or not query.isascii()
        or any(ord(c) < 33 or ord(c) >= 127 for c in query)
    ):
        raise OfficialRouteError("Unsupported official endpoint or query.", "not_found", 404)
    for pattern, methods in _FULL_ROUTES:
        if pattern.fullmatch(path):
            if method not in methods:
                raise OfficialRouteError(
                    "HTTP method is not allowed for this official endpoint.",
                    "method_not_allowed",
                    405,
                )
            return
    raise OfficialRouteError("Unsupported official endpoint.", "not_found", 404)


def _decode_json_strict(raw):
    def unique(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate field")
            obj[key] = val
        return obj

    def reject_number(_s):
        raise ValueError("nonfinite JSON number")

    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=reject_number,
        )
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise OfficialRouteError("Invalid official request body.") from exc


class OfficialRoute:
    def __init__(
        self,
        *,
        enabled,
        official_key,
        allowed_models,
        connect=None,
        full_passthrough=False,
    ):
        if not isinstance(allowed_models, (tuple, list, set, frozenset)):
            raise OfficialRouteError("Use an explicit official model allowlist.")
        if type(full_passthrough) is not bool:
            raise OfficialRouteError("full_passthrough must be a boolean.")
        if (
            enabled is not True
            or not allowed_models
            or len(allowed_models) > 32
            or any(
                not isinstance(m, str)
                or not MODEL.fullmatch(m)
                or m == "dot-window"
                or m.startswith("dot-child-")
                for m in allowed_models
            )
        ):
            raise OfficialRouteError("Official backend is not explicitly configured.")
        if (
            not isinstance(official_key, str)
            or not official_key.startswith("sk-")
            or not re.fullmatch(r"[A-Za-z0-9_-]{16,512}", official_key, re.ASCII)
        ):
            raise OfficialRouteError("Use a dedicated official API credential.")
        self._key = official_key
        self.models = frozenset(allowed_models)
        self._connect = connect or http.client.HTTPSConnection
        self.full_passthrough = full_passthrough

    @contextmanager
    def create(self, *, path, request_body):
        if (
            path not in GENERATIONS
            or type(request_body) is not bytes
            or len(request_body) > LIMIT
        ):
            raise OfficialRouteError(
                "Operation or payload is not allowed on the official route."
            )
        request = _decode_json_strict(request_body)
        _validate(path, request, self.models)
        conn = self._connect(HOST, 443, timeout=30)
        try:
            conn.request(
                "POST",
                path,
                request_body,
                {
                    "Authorization": "Bearer " + self._key,
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream"
                    if request.get("stream") is True
                    else "application/json",
                    "Accept-Encoding": "identity",
                },
            )
            with conn.getresponse() as response:
                if 300 <= response.status < 400:
                    raise OfficialRouteError(
                        "Unexpected official response redirect; no retry.",
                        "upstream_redirect",
                        502,
                    )
                headers = {
                    n.lower(): val
                    for n, val in response.getheaders()
                    if n.lower() in _FORWARDED
                    and len(val) <= 1024
                    and val.isascii()
                    and all(32 <= ord(c) < 127 for c in val)
                }
                yield response.status, headers, response
        finally:
            conn.close()

    @contextmanager
    def forward(
        self,
        *,
        method,
        path,
        query="",
        request_body=b"",
        content_type=None,
        idempotency_key=None,
    ):
        """Opt-in full OpenAI /v1 passthrough on the dedicated paid official token."""
        if not self.full_passthrough:
            raise OfficialRouteError(
                "Full official passthrough is not enabled.",
                "unsupported_official_request",
                403,
            )
        _validate_full_target(method, path, query)
        if type(request_body) is not bytes or len(request_body) > FULL_LIMIT:
            raise OfficialRouteError(
                "Request payload exceeds the official passthrough limit.",
                "request_too_large",
                413,
            )
        if method in ("GET", "DELETE") and request_body:
            raise OfficialRouteError("No request body is allowed on this operation.")
        stream_req = False
        outbound_headers = {
            "Authorization": "Bearer " + self._key,
            "Accept-Encoding": "identity",
        }
        if idempotency_key is not None:
            if not isinstance(idempotency_key, str) or not _IDEM_KEY.fullmatch(idempotency_key):
                raise OfficialRouteError("Invalid Idempotency-Key.")
            outbound_headers["Idempotency-Key"] = idempotency_key
        if request_body:
            if (
                not isinstance(content_type, str)
                or not _SAFE_CT.fullmatch(content_type.strip())
            ):
                raise OfficialRouteError(
                    "Unsupported Content-Type for official passthrough.",
                    "unsupported_media_type",
                    415,
                )
            ct_clean = content_type.strip()
            outbound_headers["Content-Type"] = ct_clean
            if ct_clean.lower().startswith("application/json"):
                parsed = _decode_json_strict(request_body)
                _require(isinstance(parsed, dict), "Expected a JSON object.")
                model = parsed.get("model")
                if path in _FULL_JSON_MODEL_REQUIRED:
                    _require(
                        isinstance(model, str) and model in self.models,
                        "Model not enabled for this official credential.",
                    )
                elif model is not None:
                    _require(
                        isinstance(model, str) and model in self.models,
                        "Model not enabled for this official credential.",
                    )
                stream_req = parsed.get("stream") is True
            elif path in _FULL_JSON_MODEL_REQUIRED:
                raise OfficialRouteError(
                    "Expected application/json for this endpoint.",
                    "unsupported_media_type",
                    415,
                )
        elif path in _FULL_JSON_MODEL_REQUIRED and method == "POST":
            raise OfficialRouteError("Empty request body.")
        if stream_req:
            outbound_headers["Accept"] = "text/event-stream"
        elif path.endswith("/content") or path == "/v1/audio/speech":
            outbound_headers["Accept"] = "*/*"
        else:
            outbound_headers["Accept"] = "application/json"
        target = f"{path}?{query}" if query else path
        conn = self._connect(HOST, 443, timeout=60)
        try:
            conn.request(
                method,
                target,
                request_body if method == "POST" else None,
                outbound_headers,
            )
            with conn.getresponse() as response:
                if 300 <= response.status < 400:
                    raise OfficialRouteError(
                        "Unexpected official response redirect; no retry.",
                        "upstream_redirect",
                        502,
                    )
                headers = {
                    n.lower(): val
                    for n, val in response.getheaders()
                    if n.lower() in _FORWARDED
                    and len(val) <= 1024
                    and val.isascii()
                    and all(32 <= ord(c) < 127 for c in val)
                }
                yield response.status, headers, response
        finally:
            conn.close()
