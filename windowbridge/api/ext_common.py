"""Pure validation, pagination, error, and multipart helpers for LocalExtensions."""

from __future__ import annotations

from email import policy as email_policy
from email.parser import BytesHeaderParser
import math
import re
from typing import Any
from urllib.parse import parse_qsl

from ..responses_protocol import Invalid, loads
from .files import MAX_FILE, MAX_MULTIPART, _BOUNDARY
from .ledger import ResourceError

class ExtensionError(ResourceError):
    """Error raised by LocalExtensions; subclasses ResourceError for HTTP mapping."""


def _fail(message: str, param: str | None = None, *, code: str = "invalid_request", status: int = 400) -> None:
    raise ExtensionError(status, code, message, param)


def _error_payload(code: str, message: str, *, status: int = 400, param: str | None = None) -> dict[str, Any]:
    return {
        "error": {
            "message": message,
            "type": "server_error" if status >= 500 else "invalid_request_error",
            "code": code,
            "param": param,
        }
    }


def _only(obj: Any, allowed: set[str] | frozenset[str] | tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(obj, dict):
        _fail("Expected a JSON object.")
    extra = obj.keys() - set(allowed)
    if extra:
        _fail("Unsupported field or query parameter.", min(extra))
    return obj


def _metadata(obj: Any) -> dict[str, str]:
    if obj is None:
        return {}
    if (
        not isinstance(obj, dict)
        or len(obj) > 16
        or any(
            not isinstance(k, str)
            or not 1 <= len(k) <= 64
            or not isinstance(v, str)
            or len(v) > 512
            for k, v in obj.items()
        )
    ):
        _fail("Expected up to 16 bounded string metadata pairs.", "metadata")
    return dict(obj)


def _finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        # Large JSON integers need not fit in a floating-point value.
        return False


def _attributes(obj: Any) -> dict[str, str | int | float | bool]:
    if obj is None:
        return {}
    if not isinstance(obj, dict) or len(obj) > 16:
        _fail("Expected up to 16 bounded attribute pairs.", "attributes")
    clean: dict[str, str | int | float | bool] = {}
    for k, v in obj.items():
        if not isinstance(k, str) or not 1 <= len(k) <= 64:
            _fail("Invalid attribute key.", "attributes")
        if isinstance(v, bool):
            clean[k] = v
        elif _finite_number(v):
            clean[k] = v
        elif isinstance(v, str) and len(v) <= 512:
            clean[k] = v
        else:
            _fail("Attribute values must be bounded strings, finite numbers, or booleans.", "attributes")
    return clean


def _parse_query(raw_query: str, allowed: set[str] | frozenset[str]) -> dict[str, str]:
    if not raw_query:
        return {}
    try:
        pairs = parse_qsl(
            raw_query,
            keep_blank_values=True,
            strict_parsing=True,
            max_num_fields=16,
        )
    except ValueError:
        _fail("Invalid query parameters.")
    q = dict(pairs)
    if len(q) != len(pairs):
        _fail("Duplicate query parameter.")
    extra = q.keys() - set(allowed)
    if extra:
        _fail("Unsupported query parameter.", min(extra))
    return q


def _page_ids(ids: list[str], q: dict[str, str], default_order: str = "desc") -> tuple[list[str], bool]:
    order = q.get("order", default_order)
    if order not in ("asc", "desc"):
        _fail("Expected order asc or desc.", "order")
    limit_str = q.get("limit", "20")
    if not isinstance(limit_str, str) or not re.fullmatch(r"(?:[1-9][0-9]?|100)", limit_str):
        _fail("Expected limit 1 through 100.", "limit")
    limit = int(limit_str)
    if "after" in q and "before" in q:
        _fail("after and before cursors are mutually exclusive.", "before")
    ordered = list(ids if order == "asc" else reversed(ids))
    if "after" in q:
        try:
            ordered = ordered[ordered.index(q["after"]) + 1 :]
        except ValueError:
            _fail("Cursor is not in this collection.", "after")
    elif "before" in q:
        try:
            ordered = ordered[: ordered.index(q["before"])]
        except ValueError:
            _fail("Cursor is not in this collection.", "before")
    return ordered[:limit], len(ordered) > limit


def _listing(data: list[dict[str, Any]], has_more: bool) -> dict[str, Any]:
    return {
        "object": "list",
        "data": data,
        "first_id": data[0]["id"] if data else None,
        "last_id": data[-1]["id"] if data else None,
        "has_more": has_more,
    }


def _decode_json_body(body: Any) -> dict[str, Any]:
    if body is None or body == b"":
        return {}
    if isinstance(body, dict):
        return body
    if isinstance(body, (bytes, bytearray)):
        try:
            decoded = loads(bytes(body).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError, Invalid):
            _fail("Expected a valid UTF-8 JSON object.", code="invalid_body")
        if not isinstance(decoded, dict):
            _fail("Expected a JSON object.", code="invalid_body")
        return decoded
    _fail("Expected a JSON object.", code="invalid_body")


def _require_empty_body(body: Any) -> None:
    if body in (None, {}, b""):
        return
    _fail("No request body is expected for this operation.", code="invalid_body")


def _parse_upload_part_multipart(body: Any, content_type: str | None) -> bytes:
    if not isinstance(body, (bytes, bytearray)):
        _fail("Expected multipart/form-data bytes.", status=415, code="unsupported_media_type")
    raw_body = bytes(body)
    if len(raw_body) > MAX_MULTIPART:
        _fail("Upload part exceeds the 4 MiB limit.", status=413, code="file_too_large")
    if (
        not isinstance(content_type, str)
        or len(content_type) > 256
        or not content_type.isascii()
        or not content_type.isprintable()
    ):
        _fail("Expected multipart/form-data.", status=415, code="unsupported_media_type")
    parsed = BytesHeaderParser(policy=email_policy.default).parsebytes(
        b"Content-Type: " + content_type.encode("ascii") + b"\r\n\r\n"
    )
    boundary = parsed.get_boundary()
    if parsed.get_content_type() != "multipart/form-data" or not _BOUNDARY.fullmatch(boundary or ""):
        _fail("Invalid multipart boundary.", code="invalid_upload")
    head = b"--" + boundary.encode("ascii")
    if not raw_body.startswith(head + b"\r\n"):
        _fail("Invalid multipart framing.", code="invalid_upload")
    rest = raw_body[len(head) + 2 :]
    parts = rest.split(b"\r\n" + head, 2)
    if len(parts) != 2 or parts[1] not in (b"--", b"--\r\n"):
        _fail("Upload part must contain exactly one 'data' field.", code="invalid_upload")
    hdr, sep, value = parts[0].partition(b"\r\n\r\n")
    if not sep or len(hdr) > 4096:
        _fail("Invalid multipart part headers.", code="invalid_upload")
    msg = BytesHeaderParser(policy=email_policy.default).parsebytes(hdr + b"\r\n\r\n")
    dispositions = msg.get_all("Content-Disposition", [])
    if (
        msg.defects
        or len(dispositions) != 1
        or dispositions[0].defects
        or msg.get_content_disposition() != "form-data"
        or set(k.lower() for k in msg.keys()) - {"content-disposition", "content-type"}
    ):
        _fail("Invalid multipart disposition.", code="invalid_upload")
    name = msg.get_param("name", header="content-disposition")
    if name != "data":
        _fail("Upload part form field must be named 'data'.", param="data", code="invalid_upload")
    if len(value) > MAX_FILE:
        _fail("Upload part exceeds the 4 MiB limit.", status=413, code="file_too_large")
    return value
