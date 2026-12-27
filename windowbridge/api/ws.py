"""Pure-stdlib RFC 6455 WebSocket Mode for OpenAI Responses (`GET /v1/responses`).

This module handles only RFC 6455 handshake/framing and Responses WebSocket
event dispatch (`response.create`, `response.cancel`, `error`). Authentication,
Host validation, and model execution stay owned by the HTTP gateway caller.
"""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import struct
import threading
from typing import Any, Callable

from ..responses_protocol import Invalid, loads

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

_OP_CONT = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA

_CLOSE_NORMAL = 1000
_CLOSE_GOING_AWAY = 1001
_CLOSE_PROTOCOL_ERROR = 1002
_CLOSE_UNSUPPORTED_DATA = 1003
_CLOSE_INVALID_PAYLOAD = 1007
_CLOSE_MESSAGE_TOO_BIG = 1009

_VALID_CLIENT_CLOSE_CODES = frozenset(
    {1000, 1001, 1002, 1003, 1007, 1008, 1009, 1010, 1011}
)
_MAX_QUEUED_CREATES = 8
_UNMASK_CHUNK = 65536


class WebSocketError(ValueError):
    """Protocol or framing violation mapped to an RFC 6455 close status code."""

    def __init__(self, close_code: int, message: str):
        super().__init__(message)
        self.close_code = close_code


def _header_values(headers: Any, name: str) -> list[str]:
    if headers is None:
        return []
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        values = get_all(name)
        return [v for v in (values or []) if isinstance(v, str)]
    target = name.lower()
    out: list[str] = []
    if isinstance(headers, dict):
        for key, value in headers.items():
            if isinstance(key, str) and key.lower() == target:
                if isinstance(value, str):
                    out.append(value)
                elif isinstance(value, (list, tuple)):
                    out.extend(v for v in value if isinstance(v, str))
    return out


def _header_tokens(headers: Any, name: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _header_values(headers, name):
        for part in raw.split(","):
            token = part.strip().lower()
            if token:
                tokens.add(token)
    return tokens


def is_websocket_upgrade(headers: Any) -> bool:
    """Return True when HTTP headers request an RFC 6455 WebSocket upgrade."""
    upgrade = _header_tokens(headers, "Upgrade")
    connection = _header_tokens(headers, "Connection")
    return "websocket" in upgrade and "upgrade" in connection


def compute_accept_key(key: str) -> str:
    """Validate an RFC 6455 Sec-WebSocket-Key and return Sec-WebSocket-Accept."""
    if (
        not isinstance(key, str)
        or not key
        or len(key) > 64
        or not key.isascii()
        or any(c.isspace() for c in key)
    ):
        raise ValueError("Invalid Sec-WebSocket-Key.")
    try:
        decoded = base64.b64decode(key.encode("ascii"), validate=True)
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Sec-WebSocket-Key must be valid base64.") from exc
    if len(decoded) != 16:
        raise ValueError("Sec-WebSocket-Key must decode to 16 bytes.")
    digest = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def _error_event(
    code: str,
    message: str,
    *,
    error_type: str = "invalid_request_error",
    param: str | None = None,
) -> dict[str, Any]:
    return {
        "type": "error",
        "error": {
            "type": error_type,
            "code": code,
            "message": message,
            "param": param,
        },
    }


def _send_http_error(
    handler: Any,
    status: int,
    code: str,
    message: str,
    *,
    extra_headers: dict[str, str] | None = None,
) -> None:
    payload = {
        "error": {
            "message": message,
            "type": "server_error" if status >= 500 else "invalid_request_error",
            "code": code,
            "param": None,
        }
    }
    data = json.dumps(
        payload, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode("ascii")
    handler.close_connection = True
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Connection", "close")
    for key, val in (extra_headers or {}).items():
        handler.send_header(key, val)
    handler.end_headers()
    handler.wfile.write(data)
    handler.wfile.flush()


def _encode_frame(opcode: int, payload: bytes) -> bytes:
    """Encode a single unmasked FIN=1 server->client RFC 6455 frame."""
    length = len(payload)
    first = 0x80 | (opcode & 0x0F)
    if length < 126:
        header = struct.pack("!BB", first, length)
    elif length <= 0xFFFF:
        header = struct.pack("!BBH", first, 126, length)
    else:
        header = struct.pack("!BBQ", first, 127, length)
    return header + payload


def _unmask(payload: bytes, mask: bytes) -> bytes:
    """XOR-unmask payload using the 4-byte RFC 6455 masking key."""
    if not payload:
        return b""
    out = bytearray(len(payload))
    repeated = mask * (_UNMASK_CHUNK // 4)
    for offset in range(0, len(payload), _UNMASK_CHUNK):
        chunk = payload[offset : offset + _UNMASK_CHUNK]
        size = len(chunk)
        key_slice = repeated if size == _UNMASK_CHUNK else (mask * ((size // 4) + 1))[:size]
        unmasked = (
            int.from_bytes(chunk, "big") ^ int.from_bytes(key_slice, "big")
        ).to_bytes(size, "big")
        out[offset : offset + size] = unmasked
    return bytes(out)


def _read_exact(stream: Any, n: int) -> bytes | None:
    if n == 0:
        return b""
    buf = bytearray()
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            if not buf:
                return None
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Unexpected EOF mid-frame.")
        buf.extend(chunk)
    return bytes(buf)


def _read_frame(stream: Any, max_frame_bytes: int) -> tuple[bool, int, bytes] | None:
    """Read one client->server RFC 6455 frame, enforcing MASK and size bounds."""
    head = _read_exact(stream, 2)
    if head is None:
        return None
    b0, b1 = head[0], head[1]
    fin = bool(b0 & 0x80)
    rsv = b0 & 0x70
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F

    if rsv != 0:
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Non-zero RSV bits are not negotiated.")
    if opcode not in (_OP_CONT, _OP_TEXT, _OP_BINARY, _OP_CLOSE, _OP_PING, _OP_PONG):
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Unsupported WebSocket opcode.")
    if not masked:
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Client WebSocket frames must be masked.")

    if length == 126:
        ext = _read_exact(stream, 2)
        if ext is None:
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Truncated 16-bit frame length.")
        length = struct.unpack("!H", ext)[0]
    elif length == 127:
        ext = _read_exact(stream, 8)
        if ext is None:
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Truncated 64-bit frame length.")
        length = struct.unpack("!Q", ext)[0]
        if length >= (1 << 63):
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Invalid 64-bit payload length.")

    is_control = opcode >= 0x8
    if is_control:
        if not fin:
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Control frames must not be fragmented.")
        if length > 125:
            raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Control frame exceeds 125 bytes.")
    elif length > max_frame_bytes:
        raise WebSocketError(_CLOSE_MESSAGE_TOO_BIG, "WebSocket frame exceeds byte limit.")

    mask = _read_exact(stream, 4)
    if mask is None:
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Truncated masking key.")
    masked_payload = _read_exact(stream, length)
    if masked_payload is None:
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Truncated frame payload.")
    return fin, opcode, _unmask(masked_payload, mask)


def _validate_close_payload(payload: bytes) -> int:
    if not payload:
        return _CLOSE_NORMAL
    if len(payload) == 1:
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Invalid 1-byte close payload.")
    code = struct.unpack("!H", payload[:2])[0]
    if code not in _VALID_CLIENT_CLOSE_CODES and not (3000 <= code <= 4999):
        raise WebSocketError(_CLOSE_PROTOCOL_ERROR, "Invalid close status code.")
    try:
        payload[2:].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WebSocketError(_CLOSE_INVALID_PAYLOAD, "Close reason must be UTF-8.") from exc
    return code


def handle_responses_ws(
    handler: Any,
    *,
    on_create: Callable[[dict[str, Any], Callable[[dict[str, Any]], None]], None],
    on_cancel: Callable[[str], Any] | None = None,
    max_frame_bytes: int = 5_000_000,
    idle_timeout: float = 300.0,
    closed_event: threading.Event | None = None,
) -> None:
    """Upgrade an authenticated GET /v1/responses request to RFC 6455 WebSocket Mode."""
    if not callable(on_create):
        raise ValueError("on_create must be callable.")
    if on_cancel is not None and not callable(on_cancel):
        raise ValueError("on_cancel must be callable or None.")
    if type(max_frame_bytes) is not int or not 1 <= max_frame_bytes <= 64 * 1024 * 1024:
        raise ValueError("max_frame_bytes must be a positive bounded integer.")
    if not isinstance(idle_timeout, (int, float)) or idle_timeout <= 0:
        raise ValueError("idle_timeout must be positive.")

    command = getattr(handler, "command", "GET")
    if command != "GET":
        _send_http_error(handler, 405, "method_not_allowed", "WebSocket upgrade requires GET.")
        return

    headers = handler.headers
    if _header_values(headers, "Origin"):
        _send_http_error(
            handler, 403, "forbidden", "Browser Origin headers are not permitted."
        )
        return

    if not is_websocket_upgrade(headers):
        _send_http_error(
            handler,
            400,
            "invalid_websocket_upgrade",
            "Expected Upgrade: websocket and Connection: Upgrade headers.",
        )
        return

    versions = [v.strip() for v in _header_values(headers, "Sec-WebSocket-Version")]
    if versions != ["13"]:
        _send_http_error(
            handler,
            426,
            "unsupported_websocket_version",
            "Sec-WebSocket-Version: 13 is required.",
            extra_headers={"Sec-WebSocket-Version": "13"},
        )
        return

    keys = [v.strip() for v in _header_values(headers, "Sec-WebSocket-Key")]
    if len(keys) != 1:
        _send_http_error(
            handler,
            400,
            "invalid_websocket_key",
            "Exactly one valid Sec-WebSocket-Key header is required.",
        )
        return

    try:
        accept = compute_accept_key(keys[0])
    except ValueError as exc:
        _send_http_error(handler, 400, "invalid_websocket_key", str(exc))
        return

    # Send RFC 6455 HTTP/1.1 101 Switching Protocols directly to guarantee HTTP/1.1 framing.
    handler.close_connection = True
    response_lines = [
        "HTTP/1.1 101 Switching Protocols",
        "Upgrade: websocket",
        "Connection: Upgrade",
        f"Sec-WebSocket-Accept: {accept}",
        "Cache-Control: no-store",
    ]
    req_id = getattr(handler, "request_id", None)
    if isinstance(req_id, str) and req_id and req_id.isascii():
        response_lines.append(f"x-request-id: {req_id}")
    raw_handshake = ("\r\n".join(response_lines) + "\r\n\r\n").encode("ascii")
    try:
        handler.wfile.write(raw_handshake)
        handler.wfile.flush()
    except OSError:
        return

    conn = getattr(handler, "connection", None) or getattr(handler, "request", None)
    if conn is not None and hasattr(conn, "settimeout"):
        try:
            conn.settimeout(float(idle_timeout))
        except OSError:
            pass

    write_lock = threading.Lock()
    closed = closed_event if closed_event is not None else threading.Event()
    close_sent = False

    def send_frame(opcode: int, payload: bytes) -> bool:
        nonlocal close_sent
        with write_lock:
            if close_sent:
                return False
            try:
                handler.wfile.write(_encode_frame(opcode, payload))
                handler.wfile.flush()
                if opcode == _OP_CLOSE:
                    close_sent = True
                return True
            except OSError:
                closed.set()
                close_sent = True
                return False

    def send_close(code: int, reason: str = "") -> None:
        reason_bytes = reason.encode("utf-8")[:123]
        payload = struct.pack("!H", code) + reason_bytes
        closed.set()
        send_frame(_OP_CLOSE, payload)

    def send_event(event_dict: dict[str, Any]) -> None:
        if closed.is_set():
            return
        if not isinstance(event_dict, dict):
            raise ValueError("WebSocket event must be a JSON object.")
        encoded = json.dumps(
            event_dict,
            ensure_ascii=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if not send_frame(_OP_TEXT, encoded):
            raise OSError("WebSocket connection closed.")

    def send_error(
        code: str,
        message: str,
        *,
        status: int = 400,
        param: str | None = None,
    ) -> None:
        err_type = "server_error" if status >= 500 else "invalid_request_error"
        try:
            send_event(_error_event(code, message, error_type=err_type, param=param))
        except OSError:
            pass

    def handle_domain_exception(exc: Exception) -> None:
        status = getattr(exc, "status", None)
        code = getattr(exc, "code", None)
        param = getattr(exc, "param", None)
        if isinstance(status, int) and isinstance(code, str):
            send_error(code, str(exc), status=status, param=param)
        elif isinstance(exc, (ValueError, Invalid)):
            send_error("invalid_request", str(exc), status=400)
        else:
            send_error(
                "server_error",
                "Internal error while handling WebSocket event.",
                status=500,
            )

    # Single sequential turn worker so Ping/Pong, Close, and response.cancel stay responsive
    # while on_create runs, with strict FIFO ordering across multi-turn response.create calls.
    create_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
        maxsize=_MAX_QUEUED_CREATES
    )

    def create_worker() -> None:
        while not closed.is_set():
            item = create_queue.get()
            try:
                if item is None or closed.is_set():
                    return
                try:
                    on_create(item, send_event)
                except OSError:
                    closed.set()
                    return
                except Exception as exc:
                    handle_domain_exception(exc)
            finally:
                create_queue.task_done()

    worker = threading.Thread(
        target=create_worker,
        daemon=True,
        name="DotWindow-responses-ws-worker",
    )
    worker.start()

    def dispatch_text(text: str) -> None:
        try:
            msg = loads(text)
        except (ValueError, RecursionError, Invalid):
            send_error("invalid_json", "Expected a valid JSON object.")
            return
        if not isinstance(msg, dict):
            send_error("invalid_request", "WebSocket message must be a JSON object.")
            return
        event_type = msg.get("type")
        if not isinstance(event_type, str) or not event_type:
            send_error(
                "invalid_request",
                "WebSocket event requires a string 'type'.",
                param="type",
            )
            return

        if event_type == "response.create":
            if "response" in msg:
                extra = set(msg) - {"type", "response", "event_id"}
                if extra or not isinstance(msg["response"], dict):
                    send_error(
                        "invalid_request",
                        "response.create with 'response' must not mix extra top-level fields.",
                        param="response",
                    )
                    return
                payload = dict(msg["response"])
            else:
                payload = {
                    k: v for k, v in msg.items() if k not in ("type", "event_id")
                }
            try:
                create_queue.put_nowait(payload)
            except queue.Full:
                send_error(
                    "busy",
                    "Too many queued response.create requests on this connection.",
                    status=429,
                )
            return

        if event_type == "response.cancel":
            extra = set(msg) - {"type", "response_id", "event_id"}
            response_id = msg.get("response_id")
            if (
                extra
                or not isinstance(response_id, str)
                or not 1 <= len(response_id) <= 128
            ):
                send_error(
                    "invalid_request",
                    "response.cancel requires a valid 'response_id'.",
                    param="response_id",
                )
                return
            if on_cancel is None:
                send_error(
                    "cancel_unsupported",
                    "Response cancellation is not enabled on this WebSocket endpoint.",
                )
                return
            try:
                result = on_cancel(response_id)
                if isinstance(result, dict):
                    send_event(result)
            except OSError:
                closed.set()
            except Exception as exc:
                handle_domain_exception(exc)
            return

        send_error(
            "unsupported_event_type",
            f"Unsupported WebSocket event type: {event_type!r}.",
            param="type",
        )

    frag_opcode: int | None = None
    frag_buf = bytearray()

    try:
        while not closed.is_set():
            frame = _read_frame(handler.rfile, max_frame_bytes)
            if frame is None:
                break
            fin, opcode, payload = frame

            if opcode == _OP_PING:
                if not send_frame(_OP_PONG, payload):
                    break
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                code = _validate_close_payload(payload)
                send_close(code)
                break

            if frag_opcode is None:
                if opcode == _OP_CONT:
                    raise WebSocketError(
                        _CLOSE_PROTOCOL_ERROR, "Unexpected continuation frame."
                    )
                if not fin:
                    frag_opcode = opcode
                    frag_buf.clear()
                    frag_buf.extend(payload)
                    continue
                msg_opcode = opcode
                msg_bytes = payload
            else:
                if opcode != _OP_CONT:
                    raise WebSocketError(
                        _CLOSE_PROTOCOL_ERROR,
                        "Expected continuation frame for fragmented message.",
                    )
                if len(frag_buf) + len(payload) > max_frame_bytes:
                    raise WebSocketError(
                        _CLOSE_MESSAGE_TOO_BIG,
                        "Fragmented WebSocket message exceeds byte limit.",
                    )
                frag_buf.extend(payload)
                if not fin:
                    continue
                msg_opcode = frag_opcode
                msg_bytes = bytes(frag_buf)
                frag_opcode = None
                frag_buf.clear()

            if msg_opcode == _OP_BINARY:
                raise WebSocketError(
                    _CLOSE_UNSUPPORTED_DATA,
                    "Binary WebSocket frames are not supported; send UTF-8 JSON text frames.",
                )
            try:
                text = msg_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WebSocketError(
                    _CLOSE_INVALID_PAYLOAD, "Text frame is not valid UTF-8."
                ) from exc
            dispatch_text(text)
    except WebSocketError as exc:
        send_close(exc.close_code, str(exc))
    except TimeoutError:
        send_close(_CLOSE_GOING_AWAY, "WebSocket idle timeout.")
    except OSError:
        closed.set()
    finally:
        closed.set()
        try:
            while not create_queue.empty():
                create_queue.get_nowait()
                create_queue.task_done()
        except queue.Empty:
            pass
        try:
            create_queue.put_nowait(None)
        except queue.Full:
            pass
        worker.join(timeout=1.0)
