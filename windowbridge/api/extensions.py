"""Opt-in local OpenAI non-chat endpoints and loopback-only adapters.

Covers Uploads, Batches, Vector Stores (DPAPI-encrypted via Ledger/Files,
deterministic local BM25 lexical search), and strictly loopback-only local
adapters for Embeddings, Audio, and Moderations. Every operation is principal-
scoped and fails closed. Never fetches remote URLs or fakes neural outputs.
"""

from __future__ import annotations

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import http.client
import math
import re
import ssl
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
from uuid import uuid4

from ..responses_protocol import Invalid, loads
from .ext_adapters import (
    LocalAdapterConfig,
    _join_adapter_path,
    _local_moderate_text,
    _resolve_loopback_target,
)
from .ext_common import (
    ExtensionError,
    _attributes,
    _decode_json_body,
    _error_payload,
    _fail,
    _finite_number,
    _listing,
    _metadata,
    _only,
    _page_ids,
    _parse_query,
    _parse_upload_part_multipart,
    _require_empty_body,
)
from .files import (
    MAX_FILE,
    MAX_MULTIPART as MAX_MULTIPART,
    PURPOSES as _FILES_PURPOSES,
    FileError,
    _valid_name,
)
from .ledger import Ledger, ResourceError, encode, missing

MAX_UPLOAD_PARTS = 64
MAX_PENDING_UPLOADS = 32
_UPLOAD_CHUNK_BYTES = 1024 * 1024  # Keeps DPAPI-protected Ledger rows < 2 MiB MAX_ROW.

MAX_BATCH_LINES = 256
MAX_ACTIVE_BATCHES = 16
_BATCH_ENDPOINTS = frozenset({"/v1/responses", "/v1/chat/completions"})

MAX_VS_FILES = 64
MAX_VS_CHUNKS_PER_FILE = 256
MAX_VS_TEXT_BYTES = 1024 * 1024  # Bounded per indexed text file inside Ledger MAX_ROW.

_UPLOAD_ID_RE = re.compile(r"upload_[0-9a-f]{32}\Z", re.ASCII)
_PART_ID_RE = re.compile(r"part_[0-9a-f]{32}\Z", re.ASCII)
_BATCH_ID_RE = re.compile(r"batch_[0-9a-f]{32}\Z", re.ASCII)
_VS_ID_RE = re.compile(r"vs_[0-9a-f]{32}\Z", re.ASCII)
_FILE_ID_RE = re.compile(r"file_[0-9a-f]{32}\Z", re.ASCII)
_MD5_RE = re.compile(r"[0-9a-fA-F]{32}\Z", re.ASCII)
_MIME_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9.+-]{0,62}/[A-Za-z0-9][A-Za-z0-9.+-]{0,62}\Z", re.ASCII
)
_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]+")

def _tokenize_lexical(text: str) -> list[str]:
    """Deterministic tokenizer supporting ASCII/Latin words and CJK unigrams/bigrams."""
    tokens: list[str] = []
    for match in _WORD_RE.finditer(text.lower()):
        part = match.group(0)
        if "\u4e00" <= part[0] <= "\u9fff":
            for ch in part:
                tokens.append(ch)
            for idx in range(len(part) - 1):
                tokens.append(part[idx : idx + 2])
        else:
            tokens.append(part)
    return tokens


def _chunk_text(text: str, *, max_chars: int, overlap_chars: int) -> list[str]:
    """Deterministically split UTF-8 text into bounded overlapping chunks."""
    stripped = text.strip()
    if not stripped:
        return []
    paragraphs = (p.strip() for p in re.split(r"\r?\n\s*\r?\n", stripped))
    chunks: list[str] = []
    current = ""

    def emit(piece: str) -> None:
        piece = piece.strip()
        if not piece:
            return
        if len(chunks) >= MAX_VS_CHUNKS_PER_FILE:
            _fail(
                "Chunking strategy produces more than 256 chunks. Use auto or larger chunks.",
                "chunking_strategy", code="too_many_chunks", status=413,
            )
        chunks.append(piece)

    for para in paragraphs:
        if not para:
            continue
        if not current:
            if len(para) <= max_chars:
                current = para
                continue
        elif len(current) + 2 + len(para) <= max_chars:
            current = current + "\n\n" + para
            continue
        else:
            emit(current)
            tail = current[-overlap_chars:] if overlap_chars > 0 else ""
            if len(tail) + 2 + len(para) <= max_chars:
                current = (tail + "\n\n" + para).strip() if tail else para
                continue
            current = ""

        # Split an oversized paragraph into bounded windows.
        step = max(1, max_chars - overlap_chars)
        pos = 0
        while pos < len(para):
            window = para[pos : pos + max_chars]
            if pos + max_chars >= len(para):
                current = window
                break
            emit(window)
            pos += step
    if current:
        emit(current)
    return chunks


def _validate_chunking_strategy(raw: Any) -> tuple[dict[str, Any], int, int]:
    if raw is None:
        raw = {"type": "auto"}
    _only(raw, {"type", "static"})
    kind = raw.get("type")
    if kind == "auto":
        if "static" in raw:
            _fail("auto chunking_strategy does not accept static options.", "chunking_strategy")
        return (
            {
                "type": "static",
                "static": {"max_chunk_size_tokens": 400, "chunk_overlap_tokens": 50},
            },
            1600,
            200,
        )
    if kind == "static":
        static = _only(raw.get("static"), {"max_chunk_size_tokens", "chunk_overlap_tokens"})
        max_tok = static.get("max_chunk_size_tokens", 800)
        if type(max_tok) is not int or not 100 <= max_tok <= 4096:
            _fail("max_chunk_size_tokens must be between 100 and 4096.", "chunking_strategy")
        overlap_tok = static.get("chunk_overlap_tokens", min(400, max_tok // 2))
        if type(overlap_tok) is not int or not 0 <= overlap_tok <= max_tok // 2:
            _fail(
                "chunk_overlap_tokens must be between 0 and half of max_chunk_size_tokens.",
                "chunking_strategy",
            )
        norm = {
            "type": "static",
            "static": {
                "max_chunk_size_tokens": max_tok,
                "chunk_overlap_tokens": overlap_tok,
            },
        }
        return norm, min(max_tok * 4, 16384), min(overlap_tok * 4, 8192)
    _fail("Unsupported chunking_strategy type.", "chunking_strategy")
    raise AssertionError("unreachable")


def _validate_filter(node: Any, depth: int = 0) -> None:
    if depth > 8 or not isinstance(node, dict):
        _fail("Invalid or excessively nested vector store filter.", "filters")
    ftype = node.get("type")
    if ftype in ("and", "or"):
        _only(node, {"type", "filters"})
        children = node.get("filters")
        if not isinstance(children, list) or not 1 <= len(children) <= 16:
            _fail("Compound filter requires 1 to 16 child filters.", "filters")
        for child in children:
            _validate_filter(child, depth + 1)
        return
    if ftype in ("eq", "ne", "gt", "gte", "lt", "lte"):
        _only(node, {"type", "key", "value"})
        key = node.get("key")
        val = node.get("value")
        if not isinstance(key, str) or not 1 <= len(key) <= 64:
            _fail("Invalid filter attribute key.", "filters")
        if isinstance(val, bool):
            if ftype not in ("eq", "ne"):
                _fail("Boolean filters support only eq/ne.", "filters")
        elif _finite_number(val):
            pass
        elif isinstance(val, str) and len(val) <= 512:
            if ftype not in ("eq", "ne"):
                _fail("String filters support only eq/ne.", "filters")
        else:
            _fail("Invalid filter value.", "filters")
        return
    _fail("Unsupported vector store filter type.", "filters")


def _match_filter(attrs: dict[str, Any], node: dict[str, Any]) -> bool:
    ftype = node["type"]
    if ftype == "and":
        return all(_match_filter(attrs, child) for child in node["filters"])
    if ftype == "or":
        return any(_match_filter(attrs, child) for child in node["filters"])
    key = node["key"]
    expected = node["value"]
    if key not in attrs:
        return ftype == "ne"
    actual = attrs[key]
    if ftype == "eq":
        return type(actual) is type(expected) and actual == expected or (
            not isinstance(actual, bool)
            and not isinstance(expected, bool)
            and isinstance(actual, (int, float))
            and isinstance(expected, (int, float))
            and actual == expected
        )
    if ftype == "ne":
        return not _match_filter(attrs, {"type": "eq", "key": key, "value": expected})
    if (
        isinstance(actual, bool)
        or isinstance(expected, bool)
        or not isinstance(actual, (int, float))
        or not isinstance(expected, (int, float))
    ):
        return False
    if ftype == "gt":
        return actual > expected
    if ftype == "gte":
        return actual >= expected
    if ftype == "lt":
        return actual < expected
    if ftype == "lte":
        return actual <= expected
    return False



class LocalExtensions:
    """Principal-scoped local OpenAI non-chat endpoints and loopback adapters."""

    def __init__(
        self,
        ledger: Ledger | None,
        files: Any | None,
        *,
        run_generation: Callable[[str, str, dict[str, Any]], Any] | None = None,
        adapters: LocalAdapterConfig | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if adapters is not None and not isinstance(adapters, LocalAdapterConfig):
            raise ValueError("adapters must be a LocalAdapterConfig instance or None.")
        if run_generation is not None and not callable(run_generation):
            raise ValueError("run_generation must be callable or None.")
        self.ledger = ledger
        self.files = files
        self.run_generation = run_generation
        self.adapters = adapters or LocalAdapterConfig()
        self.clock = clock
        self._lock = threading.RLock()
        self._retention_owner: str | None = None
        self._closed = threading.Event()
        self._batch_cancels: dict[str, threading.Event] = {}
        self._batch_futures: dict[str, Any] = {}
        self._executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="DotWindow-batch"
        )

    def close(self, wait: bool = True) -> None:
        self._closed.set()
        with self._lock:
            for ev in self._batch_cancels.values():
                ev.set()
        self._executor.shutdown(wait=wait)

    @staticmethod
    def owns_path(path: str) -> bool:
        target = urlsplit(path).path
        return (
            target == "/v1/uploads"
            or target.startswith("/v1/uploads/")
            or target == "/v1/batches"
            or target.startswith("/v1/batches/")
            or target == "/v1/vector_stores"
            or target.startswith("/v1/vector_stores/")
            or target == "/v1/embeddings"
            or target == "/v1/moderations"
            or target == "/v1/audio"
            or target.startswith("/v1/audio/")
        )

    @staticmethod
    def wants_raw_body(method: str, path: str) -> bool:
        if method != "POST":
            return False
        target = urlsplit(path).path
        if target in ("/v1/audio/transcriptions", "/v1/audio/translations"):
            return True
        if target.startswith("/v1/uploads/") and target.endswith("/parts"):
            return True
        return False

    @staticmethod
    def _owner(owner: str) -> str:
        if not isinstance(owner, str) or not owner or len(owner) > 128:
            raise ExtensionError(401, "invalid_api_key", "An authenticated owner is required.")
        return owner

    def _require_ledger(self, method: str = "POST") -> Ledger:
        if self.ledger is None:
            if method in ("GET", "DELETE"):
                raise missing()
            raise ExtensionError(
                400,
                "storage_disabled",
                "Persistent local API storage was not enabled.",
            )
        return self.ledger

    def _require_files(self) -> Any:
        if self.files is None:
            raise ExtensionError(
                404,
                "files_disabled",
                "File storage is not enabled for this instance.",
            )
        return self.files

    def dispatch(
        self,
        owner: str,
        method: str,
        path: str,
        body: Any = None,
        content_type: str | None = None,
    ) -> tuple[int, dict[str, Any] | bytes, dict[str, str]] | None:
        parts = urlsplit(path)
        if (
            parts.scheme
            or parts.netloc
            or parts.fragment
            or not parts.path.startswith("/v1/")
        ):
            return None
        target = parts.path
        if not self.owns_path(target):
            return None
        self._owner(owner)
        if method not in ("GET", "POST", "DELETE"):
            raise ExtensionError(405, "method_not_allowed", "Method not allowed.")

        seg = target[4:].split("/")
        root = seg[0]
        if root == "uploads":
            return self._dispatch_uploads(owner, method, seg[1:], parts.query, body, content_type)
        if root == "batches":
            return self._dispatch_batches(owner, method, seg[1:], parts.query, body)
        if root == "vector_stores":
            return self._dispatch_vector_stores(owner, method, seg[1:], parts.query, body)
        if root == "embeddings":
            return self._dispatch_embeddings(method, seg[1:], parts.query, body)
        if root == "audio":
            return self._dispatch_audio(method, seg[1:], parts.query, body, content_type)
        if root == "moderations":
            return self._dispatch_moderations(method, seg[1:], parts.query, body)
        return None

    # ------------------------------------------------------------------
    # Uploads API (/v1/uploads*)
    # ------------------------------------------------------------------
    @staticmethod
    def _upload_view(doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": doc["id"],
            "object": "upload",
            "bytes": doc["bytes"],
            "created_at": doc["created_at"],
            "filename": doc["filename"],
            "purpose": doc["purpose"],
            "status": doc["status"],
            "expires_at": doc["expires_at"],
            "file": doc.get("file"),
        }

    def _delete_upload_parts(self, db: Any, owner: str, upload_id: str, parts_meta: dict[str, Any]) -> None:
        for part_id, info in parts_meta.items():
            for chunk_idx in range(int(info.get("chunks", 0))):
                db.execute(
                    "DELETE FROM records WHERE owner=? AND kind=? AND rid=?",
                    (owner, "upload_part_v1", f"{upload_id}:{part_id}:{chunk_idx}"),
                )

    def _load_upload(self, db: Any, owner: str, upload_id: str, *, write: bool) -> dict[str, Any]:
        """Called at the start of the transaction, before any user mutation."""
        ledger = self._require_ledger()
        doc = ledger.get(db, owner, "upload_v1", upload_id)
        if doc["status"] == "pending" and int(self.clock()) >= doc["expires_at"]:
            self._delete_upload_parts(db, owner, upload_id, doc["parts"])
            doc.update(status="expired", parts={})
            ledger.put(db, owner, "upload_v1", upload_id, doc, update=True)
            # Persist cleanup before rejecting the expired mutation.
            if write:
                db.commit()
        if write and doc["status"] == "expired":
            raise ExtensionError(400, "upload_expired", "Upload session has expired.")
        return doc

    def _dispatch_uploads(
        self,
        owner: str,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
        content_type: str | None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        _parse_query(query, set())
        ledger = self._require_ledger(method)
        files = self._require_files()

        if not seg:
            if method != "POST":
                raise ExtensionError(405, "method_not_allowed", "Use POST /v1/uploads.")
            obj = _only(
                _decode_json_body(body),
                {"filename", "purpose", "bytes", "mime_type", "expires_after"},
            )
            filename = obj.get("filename")
            if not _valid_name(filename):
                _fail("Invalid upload filename.", "filename")
            purpose = obj.get("purpose")
            allowed_purposes = _FILES_PURPOSES | {"batch"}
            if not isinstance(purpose, str) or purpose not in allowed_purposes:
                _fail(
                    "Supported upload purposes are user_data, vision, and batch.",
                    "purpose",
                )
            total_bytes = obj.get("bytes")
            if type(total_bytes) is not int or total_bytes <= 0:
                _fail("Expected a positive integer byte count.", "bytes")
            if total_bytes > MAX_FILE:
                raise ExtensionError(
                    413,
                    "file_too_large",
                    "Local upload exceeds the 4 MiB file limit.",
                    "bytes",
                )
            mime_type = obj.get("mime_type")
            if not isinstance(mime_type, str) or not _MIME_RE.fullmatch(mime_type):
                _fail("Expected a valid MIME type.", "mime_type")

            now = int(self.clock())
            ttl_seconds = 3600
            if "expires_after" in obj and obj["expires_after"] is not None:
                exp = _only(obj["expires_after"], {"anchor", "seconds"})
                if exp.get("anchor") != "created_at":
                    _fail("expires_after.anchor must be 'created_at'.", "expires_after")
                sec = exp.get("seconds")
                if type(sec) is not int or not 3600 <= sec <= 2592000:
                    _fail(
                        "expires_after.seconds must be between 3600 and 2592000.",
                        "expires_after",
                    )
                ttl_seconds = sec

            upload_id = "upload_" + uuid4().hex
            doc = {
                "id": upload_id,
                "bytes": total_bytes,
                "created_at": now,
                "filename": filename,
                "purpose": purpose,
                "mime_type": mime_type,
                "status": "pending",
                "expires_at": now + min(ttl_seconds, ledger.ttl),
                "file": None,
                "parts": {},
                "uploaded_bytes": 0,
            }
            with self._lock, ledger.transaction() as db:
                pending_count = 0
                for existing_id in ledger.keys(db, owner, "upload_v1"):
                    existing = ledger.get(db, owner, "upload_v1", existing_id)
                    if existing.get("status") == "pending" and existing.get("expires_at", 0) > now:
                        pending_count += 1
                if pending_count >= MAX_PENDING_UPLOADS:
                    raise ExtensionError(
                        429,
                        "storage_limit",
                        "Too many active upload sessions.",
                    )
                ledger.put(db, owner, "upload_v1", upload_id, doc)
            return 200, self._upload_view(doc), {}

        upload_id = seg[0]
        if not _UPLOAD_ID_RE.fullmatch(upload_id):
            raise missing()

        if len(seg) == 1 and method == "GET":
            _require_empty_body(body)
            with self._lock, ledger.transaction() as db:
                doc = self._load_upload(db, owner, upload_id, write=False)
                return 200, self._upload_view(doc), {}

        if len(seg) != 2 or method != "POST":
            raise missing()
        action = seg[1]
        if action not in ("parts", "complete", "cancel"):
            raise missing()

        if action == "parts":
            chunk_data = _parse_upload_part_multipart(body, content_type)
            now = int(self.clock())
            part_id = "part_" + uuid4().hex
            with self._lock, ledger.transaction() as db:
                doc = self._load_upload(db, owner, upload_id, write=True)
                if doc["status"] != "pending":
                    raise ExtensionError(
                        400,
                        "invalid_upload_status",
                        f"Cannot add parts to upload in status {doc['status']!r}.",
                    )
                if len(doc["parts"]) >= MAX_UPLOAD_PARTS:
                    raise ExtensionError(
                        400,
                        "too_many_parts",
                        f"Upload supports at most {MAX_UPLOAD_PARTS} parts.",
                    )
                if doc["uploaded_bytes"] + len(chunk_data) > MAX_FILE:
                    raise ExtensionError(
                        413,
                        "file_too_large",
                        "Total uploaded bytes exceed the 4 MiB local limit.",
                    )
                num_chunks = 0
                if not chunk_data:
                    ledger.put(
                        db,
                        owner,
                        "upload_part_v1",
                        f"{upload_id}:{part_id}:0",
                        {"b64": ""},
                        expires_at=doc["expires_at"],
                    )
                    num_chunks = 1
                else:
                    for offset in range(0, len(chunk_data), _UPLOAD_CHUNK_BYTES):
                        piece = chunk_data[offset : offset + _UPLOAD_CHUNK_BYTES]
                        ledger.put(
                            db,
                            owner,
                            "upload_part_v1",
                            f"{upload_id}:{part_id}:{num_chunks}",
                            {"b64": base64.b64encode(piece).decode("ascii")},
                            expires_at=doc["expires_at"],
                        )
                        num_chunks += 1
                doc["parts"][part_id] = {
                    "created_at": now,
                    "bytes": len(chunk_data),
                    "chunks": num_chunks,
                }
                doc["uploaded_bytes"] += len(chunk_data)
                ledger.put(db, owner, "upload_v1", upload_id, doc, update=True)
            return (
                200,
                {
                    "id": part_id,
                    "object": "upload.part",
                    "created_at": now,
                    "upload_id": upload_id,
                },
                {},
            )

        if action == "cancel":
            _require_empty_body(body)
            with self._lock, ledger.transaction() as db:
                doc = self._load_upload(db, owner, upload_id, write=True)
                if doc["status"] != "pending":
                    raise ExtensionError(
                        400,
                        "invalid_upload_status",
                        f"Cannot cancel upload in status {doc['status']!r}.",
                    )
                self._delete_upload_parts(db, owner, upload_id, doc["parts"])
                doc["parts"] = {}
                doc["status"] = "cancelled"
                ledger.put(db, owner, "upload_v1", upload_id, doc, update=True)
                return 200, self._upload_view(doc), {}

        # action == "complete"
        obj = _only(_decode_json_body(body), {"part_ids", "md5"})
        part_ids = obj.get("part_ids")
        if (
            not isinstance(part_ids, list)
            or not 1 <= len(part_ids) <= MAX_UPLOAD_PARTS
            or any(not isinstance(pid, str) or not _PART_ID_RE.fullmatch(pid) for pid in part_ids)
            or len(set(part_ids)) != len(part_ids)
        ):
            _fail("Expected a non-empty list of unique upload part IDs.", "part_ids")
        md5_expected = obj.get("md5")
        if md5_expected is not None and (
            not isinstance(md5_expected, str) or not _MD5_RE.fullmatch(md5_expected)
        ):
            _fail("Expected a 32-character hexadecimal MD5 checksum.", "md5")

        with self._lock:
            with ledger.transaction() as db:
                doc = self._load_upload(db, owner, upload_id, write=True)
                if doc["status"] != "pending":
                    raise ExtensionError(
                        400,
                        "invalid_upload_status",
                        f"Cannot complete upload in status {doc['status']!r}.",
                    )
                assembled = bytearray()
                for pid in part_ids:
                    info = doc["parts"].get(pid)
                    if info is None:
                        _fail(f"Part {pid!r} does not belong to this upload.", "part_ids")
                    for chunk_idx in range(int(info["chunks"])):
                        chunk_rec = ledger.get(
                            db, owner, "upload_part_v1", f"{upload_id}:{pid}:{chunk_idx}"
                        )
                        assembled.extend(base64.b64decode(chunk_rec["b64"].encode("ascii")))
                        if len(assembled) > MAX_FILE:
                            raise ExtensionError(
                                413,
                                "file_too_large",
                                "Assembled upload exceeds 4 MiB.",
                            )
                raw_file = bytes(assembled)
                if len(raw_file) != doc["bytes"]:
                    raise ExtensionError(
                        400,
                        "invalid_upload_size",
                        f"Assembled size ({len(raw_file)} bytes) does not match declared upload bytes ({doc['bytes']}).",
                        "part_ids",
                    )
                if md5_expected is not None:
                    actual_md5 = hashlib.md5(raw_file).hexdigest()
                    if actual_md5 != md5_expected.lower():
                        raise ExtensionError(
                            400,
                            "md5_mismatch",
                            "Assembled upload MD5 checksum does not match.",
                            "md5",
                        )
                filename = doc["filename"]
                store_purpose = (
                    doc["purpose"] if doc["purpose"] in _FILES_PURPOSES else "user_data"
                )
            file_obj = files.create(owner, filename, store_purpose, raw_file)
            try:
                with ledger.transaction() as db:
                    # Another process can cancel or complete while Files writes.
                    doc = self._load_upload(db, owner, upload_id, write=True)
                    if doc["status"] != "pending":
                        _fail("Upload session is no longer pending.", code="invalid_upload_status")
                    self._delete_upload_parts(db, owner, upload_id, doc["parts"])
                    doc.update(parts={}, status="completed", file=file_obj)
                    ledger.put(db, owner, "upload_v1", upload_id, doc, update=True)
            except Exception:
                # The two stores have separate transactions. Only remove the
                # file created for this attempt if completion failed to commit.
                files.delete(owner, file_obj["id"])
                raise
            return 200, self._upload_view(doc), {}

    # ------------------------------------------------------------------
    # Batches API (/v1/batches*)
    # ------------------------------------------------------------------
    def _dispatch_batches(
        self,
        owner: str,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        ledger = self._require_ledger(method)
        if not seg:
            if method == "GET":
                _require_empty_body(body)
                q = _parse_query(query, {"limit", "order", "after", "before"})
                with self._lock, ledger.transaction() as db:
                    ids = ledger.keys(db, owner, "batch_v1")
                    selected, has_more = _page_ids(ids, q, "desc")
                    rows = [ledger.get(db, owner, "batch_v1", bid) for bid in selected]
                return 200, _listing(rows, has_more), {}
            if method != "POST":
                raise ExtensionError(405, "method_not_allowed", "Use GET or POST /v1/batches.")
            _parse_query(query, set())
            files = self._require_files()
            if self.run_generation is None:
                return (
                    501,
                    _error_payload(
                        "batch_runner_unavailable",
                        "Batch execution is not configured on this instance.",
                        status=501,
                    ),
                    {},
                )
            obj = _only(
                _decode_json_body(body),
                {"input_file_id", "endpoint", "completion_window", "metadata"},
            )
            input_file_id = obj.get("input_file_id")
            if not isinstance(input_file_id, str) or not _FILE_ID_RE.fullmatch(input_file_id):
                _fail("Expected a valid input_file_id.", "input_file_id")
            endpoint = obj.get("endpoint")
            if not isinstance(endpoint, str) or endpoint not in _BATCH_ENDPOINTS:
                _fail(
                    "endpoint must be /v1/responses or /v1/chat/completions.",
                    "endpoint",
                    code="unsupported_parameter",
                )
            completion_window = obj.get("completion_window")
            if completion_window != "24h":
                _fail(
                    "completion_window must be '24h'.",
                    "completion_window",
                    code="unsupported_parameter",
                )
            meta = _metadata(obj.get("metadata"))

            file_meta = files.get(owner, input_file_id)
            if file_meta.get("purpose") not in {"batch", "user_data"}:
                _fail(
                    "Batch input file must have purpose 'batch' or 'user_data'.",
                    "input_file_id",
                )
            raw_bytes = files.contents(owner, input_file_id)
            try:
                raw_text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                _fail("Batch input file must be valid UTF-8 JSONL.", "input_file_id")
            if "\x00" in raw_text:
                _fail("Batch input file must not contain NUL bytes.", "input_file_id")
            # JSONL separates records at LF (optionally CRLF). Unicode paragraph
            # separators inside a JSON string belong to the input itself.
            raw_lines = [line for line in raw_text.split("\n") if line.strip()]
            if not raw_lines:
                _fail("Batch input file contains no JSONL requests.", "input_file_id")
            if len(raw_lines) > MAX_BATCH_LINES:
                _fail(
                    f"Batch input supports at most {MAX_BATCH_LINES} lines.",
                    "input_file_id",
                )

            now = int(self.clock())
            batch_id = "batch_" + uuid4().hex
            batch_doc: dict[str, Any] = {
                "id": batch_id,
                "object": "batch",
                "endpoint": endpoint,
                "errors": None,
                "input_file_id": input_file_id,
                "completion_window": completion_window,
                "status": "validating",
                "output_file_id": None,
                "error_file_id": None,
                "in_progress_at": None,
                "expires_at": now + 86400,
                "finalizing_at": None,
                "completed_at": None,
                "failed_at": None,
                "expired_at": None,
                "cancelling_at": None,
                "cancelled_at": None,
                "created_at": now,
                "request_counts": {
                    "total": len(raw_lines),
                    "completed": 0,
                    "failed": 0,
                },
                "metadata": meta,
            }
            cancel_event = threading.Event()
            with self._lock:
                if self._closed.is_set():
                    raise ExtensionError(503, "server_closing", "Batch runner is shutting down.")
                if len(self._batch_cancels) >= MAX_ACTIVE_BATCHES:
                    raise ExtensionError(429, "busy", "Too many active batch jobs.")
                with ledger.transaction() as db:
                    ledger.put(db, owner, "batch_v1", batch_id, batch_doc)
                self._batch_cancels[batch_id] = cancel_event
                self._batch_futures[batch_id] = self._executor.submit(
                    self._run_batch_job,
                    owner,
                    batch_id,
                    endpoint,
                    raw_lines,
                    cancel_event,
                )
            return 200, dict(batch_doc), {}

        batch_id = seg[0]
        if not _BATCH_ID_RE.fullmatch(batch_id):
            raise missing()
        _parse_query(query, set())

        if len(seg) == 1 and method == "GET":
            _require_empty_body(body)
            with self._lock, ledger.transaction() as db:
                return 200, ledger.get(db, owner, "batch_v1", batch_id), {}

        if len(seg) == 2 and seg[1] == "cancel" and method == "POST":
            _require_empty_body(body)
            now = int(self.clock())
            with self._lock, ledger.transaction() as db:
                doc = ledger.get(db, owner, "batch_v1", batch_id)
                if doc["status"] in {"completed", "failed", "cancelled", "expired"}:
                    raise ExtensionError(
                        400,
                        "invalid_batch_status",
                        f"Cannot cancel batch in terminal status {doc['status']!r}.",
                    )
                ev = self._batch_cancels.get(batch_id)
                if ev is not None:
                    ev.set()
                    doc["status"] = "cancelling"
                    if doc["cancelling_at"] is None:
                        doc["cancelling_at"] = now
                else:
                    doc["status"] = "cancelled"
                    doc["cancelled_at"] = now
                ledger.put(db, owner, "batch_v1", batch_id, doc, update=True)
                return 200, dict(doc), {}

        raise missing()

    def _update_batch(self, owner: str, batch_id: str, mutator: Callable[[dict[str, Any]], None]) -> None:
        if self.ledger is None:
            return
        with self._lock, self.ledger.transaction() as db:
            doc = self.ledger.get(db, owner, "batch_v1", batch_id)
            mutator(doc)
            self.ledger.put(db, owner, "batch_v1", batch_id, doc, update=True)

    def _batch_line(self, owner, endpoint, line, index, seen):
        """Run at most one request. Serialize before retaining any result."""
        rid = "batch_req_" + uuid4().hex
        custom_id = f"line-{index}"

        def failed(code, message):
            return False, encode({
                "id": rid, "custom_id": custom_id, "response": None,
                "error": {"code": code, "message": message},
            })

        try:
            entry = loads(line)
        except (ValueError, RecursionError):
            return failed("invalid_batch_line", "Line is not valid JSON.")
        cid = entry.get("custom_id") if isinstance(entry, dict) else None
        if not isinstance(cid, str) or not 1 <= len(cid) <= 128:
            return failed("invalid_batch_line", "Expected a custom_id of 1 to 128 characters.")
        try:
            cid.encode("utf-8")
        except UnicodeError:
            return failed("invalid_batch_line", "Expected a valid UTF-8 custom_id.")
        custom_id = cid
        if (cid in seen or entry.get("method") != "POST" or entry.get("url") != endpoint
                or not isinstance(entry.get("body"), dict)):
            return failed("invalid_batch_line", "Expected unique custom_id, POST, matching url, and JSON object body.")
        seen.add(cid)
        try:
            result = self.run_generation(owner, endpoint, entry["body"])
        except (Invalid, FileError, ResourceError) as exc:
            return failed(exc.code, str(exc))
        except Exception:  # noqa: BLE001 -- do not persist arbitrary backend exception text
            return failed("batch_execution_error", "The batch request could not be completed.")
        if isinstance(result, tuple) and len(result) == 2:
            status, payload = result
        else:
            status, payload = 200, result
        if type(status) is not int or not isinstance(payload, dict):
            return failed("invalid_backend_reply", "Expected a JSON response from the batch runner.")
        success = 200 <= status < 300
        error = None
        if not success:
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            error = {
                "code": str(err.get("code") or f"http_{status}"),
                "message": str(err.get("message") or f"Request failed with status {status}."),
            }
        try:
            return success, encode({
                "id": rid, "custom_id": cid,
                "response": {"status_code": status, "request_id": "req_" + uuid4().hex, "body": payload},
                "error": error,
            })
        except ResourceError:
            return failed("invalid_backend_reply", "Batch response was not valid JSON.")

    def _run_batch_job(
        self,
        owner: str,
        batch_id: str,
        endpoint: str,
        raw_lines: list[str],
        cancel_event: threading.Event,
    ) -> None:
        outputs, errors = bytearray(), bytearray()
        file_error = None
        completed_count = 0
        failed_count = 0
        seen_custom_ids: set[str] = set()

        try:
            if cancel_event.is_set() or self._closed.is_set():
                now = int(self.clock())
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d: d.update(status="cancelled", cancelled_at=now),
                )
                return

            now = int(self.clock())
            self._update_batch(
                owner,
                batch_id,
                lambda d: d.update(
                    status="cancelling" if d["status"] == "cancelling" else "in_progress",
                    in_progress_at=now,
                ),
            )

            for idx, line in enumerate(raw_lines):
                if cancel_event.is_set() or self._closed.is_set():
                    break
                ok, row = self._batch_line(owner, endpoint, line, idx, seen_custom_ids)
                target = outputs if ok else errors
                if len(target) + len(row) + 1 > MAX_FILE:
                    # Preserve earlier lines. Do not keep sending work once its
                    # result can no longer be returned through the Files API.
                    file_error = f"Batch result would exceed the file limit at item {idx + 1}."
                    failed_count += 1
                else:
                    target.extend(row)
                    target.append(10)
                    if ok:
                        completed_count += 1
                    else:
                        failed_count += 1
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d, c=completed_count, f=failed_count: d["request_counts"].update(
                        completed=c, failed=f
                    ),
                )
                if file_error:
                    break

            output_file_id: str | None = None
            error_file_id: str | None = None
            store_purpose = "batch" if "batch" in _FILES_PURPOSES else "user_data"
            try:
                if outputs and self.files is not None:
                    output_file_id = self.files.create(
                        owner, f"{batch_id}_output.jsonl", store_purpose, bytes(outputs)
                    )["id"]
                if errors and self.files is not None:
                    error_file_id = self.files.create(
                        owner, f"{batch_id}_errors.jsonl", store_purpose, bytes(errors)
                    )["id"]
            except (FileError, ResourceError, ValueError) as exc:
                file_error = str(exc)

            now = int(self.clock())
            if file_error is not None:
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d: d.update(
                        status="failed",
                        failed_at=now,
                        output_file_id=output_file_id,
                        error_file_id=error_file_id,
                        errors={
                            "object": "list",
                            "data": [{"code": "output_storage_error", "message": file_error}],
                        },
                    ),
                )
            elif cancel_event.is_set() or self._closed.is_set():
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d: d.update(
                        status="cancelled",
                        cancelled_at=now,
                        output_file_id=output_file_id,
                        error_file_id=error_file_id,
                    ),
                )
            else:
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d: d.update(
                        status="completed",
                        finalizing_at=now,
                        completed_at=now,
                        output_file_id=output_file_id,
                        error_file_id=error_file_id,
                    ),
                )
        except Exception:  # noqa: BLE001 -- persist a generic terminal error, never exception internals
            now = int(self.clock())
            try:
                self._update_batch(
                    owner,
                    batch_id,
                    lambda d: d.update(
                        status="failed",
                        failed_at=now,
                        errors={
                            "object": "list",
                            "data": [{"code": "batch_runner_error", "message": "The local batch runner stopped unexpectedly."}],
                        },
                    ),
                )
            except Exception:
                pass
        finally:
            with self._lock:
                self._batch_cancels.pop(batch_id, None)
                self._batch_futures.pop(batch_id, None)

    # ------------------------------------------------------------------
    # Vector Stores API (/v1/vector_stores*)
    # ------------------------------------------------------------------
    @staticmethod
    def _vs_view(doc: dict[str, Any]) -> dict[str, Any]:
        total = len(doc["file_ids"])
        return {
            "id": doc["id"],
            "object": "vector_store",
            "created_at": doc["created_at"],
            "name": doc["name"],
            "usage_bytes": doc["usage_bytes"],
            "file_counts": {
                "in_progress": 0,
                "completed": total,
                "failed": 0,
                "cancelled": 0,
                "total": total,
            },
            "status": "completed",
            "expires_after": doc.get("expires_after"),
            "expires_at": doc.get("expires_at"),
            "last_active_at": doc["last_active_at"],
            "metadata": doc["metadata"],
        }

    @staticmethod
    def _vs_file_view(vs_id: str, fdoc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": fdoc["file_id"],
            "object": "vector_store.file",
            "usage_bytes": fdoc["usage_bytes"],
            "created_at": fdoc["created_at"],
            "vector_store_id": vs_id,
            "status": fdoc["status"],
            "last_error": None,
            "chunking_strategy": fdoc["chunking_strategy"],
            "attributes": fdoc["attributes"],
        }

    @staticmethod
    def _validate_vs_expires_after(raw: Any) -> dict[str, Any] | None:
        if raw is None:
            return None
        exp = _only(raw, {"anchor", "days"})
        if exp.get("anchor") != "last_active_at":
            _fail("expires_after.anchor must be 'last_active_at'.", "expires_after")
        days = exp.get("days")
        if type(days) is not int or not 1 <= days <= 365:
            _fail("expires_after.days must be between 1 and 365.", "expires_after")
        return {"anchor": "last_active_at", "days": days}

    def _save_vs(self, db: Any, owner: str, doc: dict[str, Any], *, create: bool = False,
                 reconcile: bool = False) -> None:
        """Keep metadata and indexed rows on the same deadline, including late attachments."""
        ledger = self._require_ledger()
        if not reconcile:
            doc["last_active_at"] = int(self.clock())
        deadline = doc["created_at"] + ledger.ttl
        if doc.get("expires_after"):
            deadline = min(deadline, doc["last_active_at"] + doc["expires_after"]["days"] * 86400)
        changed = doc.get("expires_at") != deadline
        doc["expires_at"] = deadline
        vs_id = doc["id"]
        if not reconcile or changed:
            ledger.put(db, owner, "vector_store_v1", vs_id, doc, update=not create)
        db.execute(
            "UPDATE records SET expires=? WHERE owner=? AND kind='vector_store_v1' AND rid=? AND expires<>?",
            (deadline, owner, vs_id, deadline),
        )
        db.executemany(
            "UPDATE records SET expires=? WHERE owner=? AND kind='vector_store_file_v1' AND rid=? AND expires<>?",
            ((deadline, owner, f"{vs_id}:{fid}", deadline) for fid in doc["file_ids"]),
        )

    def _reconcile_vs_retention(self, ledger: Ledger, owner: str) -> None:
        # Older builds wrote the requested expiry only to encrypted metadata.
        # Perform the repair separately so an ensuing 404 cannot undo cleanup.
        with self._lock:
            if self._retention_owner == owner:
                return
            with ledger.transaction() as db:
                parents = set(ledger.keys(db, owner, "vector_store_v1"))
                for vs_id in parents:
                    doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                    self._save_vs(db, owner, doc, reconcile=True)
                for rid in ledger.keys(db, owner, "vector_store_file_v1"):
                    if rid.partition(":")[0] not in parents:
                        ledger.remove(db, owner, "vector_store_file_v1", rid)
            self._retention_owner = owner

    def _index_vs_file(
        self,
        db: Any,
        owner: str,
        vs_doc: dict[str, Any],
        file_id: str,
        *,
        attributes: dict[str, Any],
        chunking_raw: Any,
    ) -> dict[str, Any]:
        files = self._require_files()
        if not isinstance(file_id, str) or not _FILE_ID_RE.fullmatch(file_id):
            _fail("Expected a valid file_id.", "file_id")
        vs_id = vs_doc["id"]
        if file_id in vs_doc["file_ids"]:
            raise ExtensionError(
                409,
                "duplicate_file",
                "File is already attached to this vector store.",
                "file_id",
            )
        if len(vs_doc["file_ids"]) >= MAX_VS_FILES:
            raise ExtensionError(
                400,
                "storage_limit",
                f"Vector store supports at most {MAX_VS_FILES} files.",
            )
        file_meta = files.get(owner, file_id)
        raw_bytes = files.contents(owner, file_id)
        if len(raw_bytes) > MAX_VS_TEXT_BYTES:
            raise ExtensionError(
                413,
                "file_too_large",
                "Indexed UTF-8 file exceeds the 1 MiB vector store text limit.",
                "file_id",
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            _fail(
                "Local vector store only indexes valid UTF-8 text files.",
                "file_id",
                code="unsupported_file_encoding",
            )
        if "\x00" in text:
            _fail(
                "Local vector store does not index binary files with NUL bytes.",
                "file_id",
                code="unsupported_file_encoding",
            )
        strategy, max_chars, overlap_chars = _validate_chunking_strategy(chunking_raw)
        try:
            chunks = _chunk_text(text, max_chars=max_chars, overlap_chars=overlap_chars)
        except ExtensionError as exc:
            if exc.code != "too_many_chunks" or (chunking_raw and chunking_raw["type"] == "static"):
                raise
            # Paragraph boundaries can waste almost a whole window. For long
            # auto input use evenly spaced windows that always include the tail.
            step = max(max_chars - overlap_chars, 4 * math.ceil(len(text) / (4 * MAX_VS_CHUNKS_PER_FILE)))
            max_chars = step + overlap_chars
            chunks = []
            for offset in range(0, len(text), step):
                piece = text[offset : offset + max_chars].strip()
                if piece:
                    chunks.append(piece)
                if offset + max_chars >= len(text):
                    break
            strategy["static"] = {
                "max_chunk_size_tokens": math.ceil(max_chars / 4),
                "chunk_overlap_tokens": math.ceil(overlap_chars / 4),
            }
        now = int(self.clock())
        fdoc = {
            "file_id": file_id,
            "filename": file_meta["filename"],
            "usage_bytes": len(raw_bytes),
            "created_at": now,
            "status": "completed",
            "chunking_strategy": strategy,
            "attributes": attributes,
            "chunks": chunks,
        }
        assert self.ledger is not None
        self.ledger.put(db, owner, "vector_store_file_v1", f"{vs_id}:{file_id}", fdoc)
        vs_doc["file_ids"].append(file_id)
        vs_doc["usage_bytes"] += len(raw_bytes)
        return fdoc

    def _dispatch_vector_stores(
        self,
        owner: str,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        ledger = self._require_ledger(method)
        self._reconcile_vs_retention(ledger, owner)
        if not seg:
            if method == "GET":
                _require_empty_body(body)
                q = _parse_query(query, {"limit", "order", "after", "before"})
                with self._lock, ledger.transaction() as db:
                    ids = ledger.keys(db, owner, "vector_store_v1")
                    selected, has_more = _page_ids(ids, q, "desc")
                    rows = [
                        self._vs_view(ledger.get(db, owner, "vector_store_v1", vid))
                        for vid in selected
                    ]
                return 200, _listing(rows, has_more), {}
            if method != "POST":
                raise ExtensionError(405, "method_not_allowed", "Use GET or POST /v1/vector_stores.")
            _parse_query(query, set())
            obj = _only(
                _decode_json_body(body),
                {"name", "file_ids", "metadata", "chunking_strategy", "expires_after"},
            )
            name = obj.get("name", "")
            if name is None:
                name = ""
            if not isinstance(name, str) or len(name) > 256:
                _fail("Vector store name must be a string up to 256 characters.", "name")
            meta = _metadata(obj.get("metadata"))
            file_ids = obj.get("file_ids", [])
            if file_ids is None:
                file_ids = []
            if (
                not isinstance(file_ids, list)
                or len(file_ids) > MAX_VS_FILES
                or any(not isinstance(fid, str) or not _FILE_ID_RE.fullmatch(fid) for fid in file_ids)
                or len(set(file_ids)) != len(file_ids)
            ):
                _fail(f"Expected up to {MAX_VS_FILES} unique file_ids.", "file_ids")
            now = int(self.clock())
            exp_after = self._validate_vs_expires_after(obj.get("expires_after"))
            chunking_raw = obj.get("chunking_strategy")
            _validate_chunking_strategy(chunking_raw)

            vs_id = "vs_" + uuid4().hex
            vs_doc: dict[str, Any] = {
                "id": vs_id,
                "created_at": now,
                "last_active_at": now,
                "name": name,
                "usage_bytes": 0,
                "file_ids": [],
                "expires_after": exp_after,
                "metadata": meta,
            }
            with self._lock, ledger.transaction() as db:
                for fid in file_ids:
                    self._index_vs_file(
                        db,
                        owner,
                        vs_doc,
                        fid,
                        attributes={},
                        chunking_raw=chunking_raw,
                    )
                self._save_vs(db, owner, vs_doc, create=True)
            return 200, self._vs_view(vs_doc), {}

        vs_id = seg[0]
        if not _VS_ID_RE.fullmatch(vs_id):
            raise missing()

        if len(seg) == 1:
            _parse_query(query, set())
            with self._lock, ledger.transaction() as db:
                vs_doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                if method == "GET":
                    _require_empty_body(body)
                    return 200, self._vs_view(vs_doc), {}
                if method == "POST":
                    obj = _only(_decode_json_body(body), {"name", "metadata", "expires_after"})
                    if "name" in obj:
                        name = obj["name"] if obj["name"] is not None else ""
                        if not isinstance(name, str) or len(name) > 256:
                            _fail("Invalid vector store name.", "name")
                        vs_doc["name"] = name
                    if "metadata" in obj:
                        vs_doc["metadata"] = _metadata(obj["metadata"])
                    if "expires_after" in obj:
                        vs_doc["expires_after"] = self._validate_vs_expires_after(obj["expires_after"])
                    self._save_vs(db, owner, vs_doc)
                    return 200, self._vs_view(vs_doc), {}
                if method == "DELETE":
                    _require_empty_body(body)
                    for fid in vs_doc["file_ids"]:
                        db.execute(
                            "DELETE FROM records WHERE owner=? AND kind=? AND rid=?",
                            (owner, "vector_store_file_v1", f"{vs_id}:{fid}"),
                        )
                    ledger.remove(db, owner, "vector_store_v1", vs_id)
                    return (
                        200,
                        {"id": vs_id, "object": "vector_store.deleted", "deleted": True},
                        {},
                    )
            raise ExtensionError(405, "method_not_allowed", "Method not allowed.")

        sub = seg[1]
        if sub == "files":
            if len(seg) == 2:
                if method == "GET":
                    _require_empty_body(body)
                    q = _parse_query(query, {"limit", "order", "after", "before", "filter"})
                    status_filter = q.pop("filter", None)
                    if status_filter is not None and status_filter not in {
                        "in_progress",
                        "completed",
                        "failed",
                        "cancelled",
                    }:
                        _fail("Invalid vector store file filter.", "filter")
                    with self._lock, ledger.transaction() as db:
                        vs_doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                        fids = list(vs_doc["file_ids"])
                        if status_filter is not None and status_filter != "completed":
                            fids = []
                        selected, has_more = _page_ids(fids, q, "desc")
                        rows = [
                            self._vs_file_view(
                                vs_id,
                                ledger.get(db, owner, "vector_store_file_v1", f"{vs_id}:{fid}"),
                            )
                            for fid in selected
                        ]
                    return 200, _listing(rows, has_more), {}
                if method == "POST":
                    _parse_query(query, set())
                    obj = _only(
                        _decode_json_body(body),
                        {"file_id", "attributes", "chunking_strategy"},
                    )
                    attrs = _attributes(obj.get("attributes"))
                    with self._lock, ledger.transaction() as db:
                        vs_doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                        fdoc = self._index_vs_file(
                            db,
                            owner,
                            vs_doc,
                            obj.get("file_id"),
                            attributes=attrs,
                            chunking_raw=obj.get("chunking_strategy"),
                        )
                        self._save_vs(db, owner, vs_doc)
                    return 200, self._vs_file_view(vs_id, fdoc), {}
                raise ExtensionError(405, "method_not_allowed", "Method not allowed.")

            if len(seg) == 3:
                _parse_query(query, set())
                file_id = seg[2]
                if not _FILE_ID_RE.fullmatch(file_id):
                    raise missing()
                with self._lock, ledger.transaction() as db:
                    vs_doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                    if file_id not in vs_doc["file_ids"]:
                        raise missing()
                    rid = f"{vs_id}:{file_id}"
                    if method == "GET":
                        _require_empty_body(body)
                        fdoc = ledger.get(db, owner, "vector_store_file_v1", rid)
                        return 200, self._vs_file_view(vs_id, fdoc), {}
                    if method == "DELETE":
                        _require_empty_body(body)
                        fdoc = ledger.get(db, owner, "vector_store_file_v1", rid)
                        ledger.remove(db, owner, "vector_store_file_v1", rid)
                        vs_doc["file_ids"] = [x for x in vs_doc["file_ids"] if x != file_id]
                        vs_doc["usage_bytes"] = max(0, vs_doc["usage_bytes"] - fdoc["usage_bytes"])
                        self._save_vs(db, owner, vs_doc)
                        return (
                            200,
                            {
                                "id": file_id,
                                "object": "vector_store.file.deleted",
                                "deleted": True,
                            },
                            {},
                        )
                raise ExtensionError(405, "method_not_allowed", "Method not allowed.")
            raise missing()

        if sub == "search" and len(seg) == 2:
            if method != "POST":
                raise ExtensionError(405, "method_not_allowed", "Use POST for vector store search.")
            _parse_query(query, set())
            obj = _only(
                _decode_json_body(body),
                {"query", "max_num_results", "filters", "ranking_options", "rewrite_query"},
            )
            raw_query = obj.get("query")
            if isinstance(raw_query, str):
                if not raw_query.strip() or len(raw_query) > 4096:
                    _fail("Expected a non-empty query string up to 4096 characters.", "query")
                queries = [raw_query]
            elif isinstance(raw_query, list) and 1 <= len(raw_query) <= 8:
                if any(not isinstance(q, str) or not q.strip() or len(q) > 4096 for q in raw_query):
                    _fail("Each search query must be a non-empty bounded string.", "query")
                queries = list(raw_query)
            else:
                _fail("query must be a non-empty string or list of up to 8 strings.", "query")

            max_results = obj.get("max_num_results", 10)
            if type(max_results) is not int or not 1 <= max_results <= 50:
                _fail("max_num_results must be between 1 and 50.", "max_num_results")

            filters = obj.get("filters")
            if filters is not None:
                _validate_filter(filters)

            score_threshold = 0.0
            if "ranking_options" in obj and obj["ranking_options"] is not None:
                ro = _only(obj["ranking_options"], {"ranker", "score_threshold"})
                if "ranker" in ro and ro["ranker"] not in ("auto", "default-2024-11-15"):
                    _fail("Unsupported ranker option.", "ranking_options")
                if "score_threshold" in ro:
                    st = ro["score_threshold"]
                    if not _finite_number(st) or not 0 <= st <= 1:
                        _fail("score_threshold must be between 0 and 1.", "ranking_options")
                    score_threshold = float(st)

            if "rewrite_query" in obj and type(obj["rewrite_query"]) is not bool:
                _fail("rewrite_query must be boolean.", "rewrite_query")

            query_order = {term: i for i, term in enumerate(dict.fromkeys(_tokenize_lexical(" ".join(queries))))}
            n_docs = total_terms = 0
            df: Counter[str] = Counter()
            candidates: list[dict[str, Any]] = []
            with self._lock, ledger.transaction() as db:
                vs_doc = ledger.get(db, owner, "vector_store_v1", vs_id)
                for fid in vs_doc["file_ids"]:
                    fdoc = ledger.get(db, owner, "vector_store_file_v1", f"{vs_id}:{fid}")
                    attrs = fdoc.get("attributes") or {}
                    if filters is not None and not _match_filter(attrs, filters):
                        continue
                    for cidx, chunk_text in enumerate(fdoc.get("chunks") or []):
                        toks = _tokenize_lexical(chunk_text)
                        if not toks:
                            continue
                        # Every document contributes to BM25 length statistics,
                        # but only terms from the query can contribute a score.
                        n_docs += 1
                        total_terms += len(toks)
                        tf = Counter(token for token in toks if token in query_order)
                        if not tf:
                            continue
                        df.update(tf.keys())
                        candidates.append(
                            {
                                "file_id": fid,
                                "filename": fdoc["filename"],
                                "attributes": attrs,
                                "chunk_index": cidx,
                                "text": chunk_text,
                                "tf": tf,
                                "dl": len(toks),
                            }
                        )

                if vs_doc["last_active_at"] != int(self.clock()):
                    self._save_vs(db, owner, vs_doc)

            scored: list[tuple[float, str, int, dict[str, Any]]] = []
            if candidates:
                avgdl = total_terms / n_docs
                weights = {t: math.log(1.0 + (n_docs - count + 0.5) / (count + 0.5)) for t, count in df.items()}
                k1, b = 1.5, 0.75
                for c in candidates:
                    raw_score = 0.0
                    dl_norm = 1.0 - b + b * (c["dl"] / avgdl) if avgdl > 0 else 1.0
                    for term in sorted(c["tf"], key=query_order.__getitem__):
                        tf_val = c["tf"][term]
                        idf = weights[term]
                        raw_score += idf * (tf_val * (k1 + 1.0)) / (tf_val + k1 * dl_norm)
                    if raw_score <= 0.0:
                        continue
                    norm_score = round(raw_score / (raw_score + 1.0), 6)
                    if norm_score < score_threshold:
                        continue
                    scored.append((norm_score, c["file_id"], c["chunk_index"], c))

            scored.sort(key=lambda row: (-row[0], row[1], row[2]))
            results = [
                {
                    "file_id": item["file_id"],
                    "filename": item["filename"],
                    "score": score,
                    "attributes": item["attributes"],
                    "content": [{"type": "text", "text": item["text"]}],
                }
                for score, _fid, _cidx, item in scored[:max_results]
            ]
            return (
                200,
                {
                    "object": "vector_store.search_results.page",
                    "search_query": queries,
                    "data": results,
                    "has_more": False,
                    "next_page": None,
                },
                {"X-DotWindow-Search": "local-lexical"},
            )

        raise missing()

    # ------------------------------------------------------------------
    # Pluggable Loopback-Only Local Adapters (/v1/embeddings, /v1/audio/*, /v1/moderations)
    # ------------------------------------------------------------------
    def _adapter_unconfigured(self, env_var: str, capability: str) -> tuple[int, dict[str, Any], dict[str, str]]:
        return (
            501,
            _error_payload(
                "adapter_not_configured",
                f"No loopback {capability} adapter is configured (set {env_var}).",
                status=501,
            ),
            {},
        )

    def _forward_loopback(
        self,
        base_url: str,
        endpoint_path: str,
        payload_bytes: bytes,
        content_type: str,
    ) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
        if len(payload_bytes) > self.adapters.max_request_bytes:
            raise ExtensionError(
                413,
                "request_too_large",
                "Request payload exceeds the configured local adapter limit.",
            )
        parsed = urlsplit(base_url)
        connect_ip, port, host_header = _resolve_loopback_target(parsed)
        target_path = _join_adapter_path(parsed.path, endpoint_path)
        headers = {
            "Host": host_header,
            "Content-Type": content_type,
            "Content-Length": str(len(payload_bytes)),
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                connect_ip,
                port,
                timeout=float(self.adapters.timeout),
                context=ssl.create_default_context(),
            )
        else:
            conn = http.client.HTTPConnection(
                connect_ip,
                port,
                timeout=float(self.adapters.timeout),
            )
        try:
            conn.request("POST", target_path, body=payload_bytes, headers=headers)
            resp = conn.getresponse()
            if 300 <= resp.status < 400:
                raise ExtensionError(
                    502,
                    "upstream_redirect",
                    "Local adapter returned a redirect; redirects are forbidden.",
                )
            raw = resp.read(self.adapters.max_response_bytes + 1)
            if len(raw) > self.adapters.max_response_bytes:
                raise ExtensionError(
                    502,
                    "upstream_too_large",
                    "Local adapter response exceeded the configured byte limit.",
                )
            resp_ct = (resp.getheader("Content-Type") or "").strip()
            extra_headers: dict[str, str] = {"X-DotWindow-Backend": "local-adapter"}
            safe_ct = (
                resp_ct
                if resp_ct
                and len(resp_ct) <= 128
                and resp_ct.isascii()
                and all(32 <= ord(c) < 127 for c in resp_ct)
                else ""
            )
            media_type = safe_ct.split(";", 1)[0].strip().lower()
            if media_type == "application/json" or media_type.endswith("+json"):
                try:
                    decoded = loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError, RecursionError, Invalid):
                    raise ExtensionError(
                        502,
                        "invalid_backend_reply",
                        "Local adapter returned malformed JSON.",
                    ) from None
                if not isinstance(decoded, dict):
                    raise ExtensionError(
                        502,
                        "invalid_backend_reply",
                        "Local adapter returned a non-object JSON payload.",
                    )
                return resp.status, decoded, extra_headers
            if safe_ct:
                extra_headers["Content-Type"] = safe_ct
            return resp.status, raw, extra_headers
        except ExtensionError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            raise ExtensionError(
                502,
                "adapter_unavailable",
                "Configured local loopback adapter is unreachable or failed.",
            ) from exc
        finally:
            conn.close()

    def _dispatch_embeddings(
        self,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
    ) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
        if seg:
            raise missing()
        if method != "POST":
            raise ExtensionError(405, "method_not_allowed", "Use POST /v1/embeddings.")
        _parse_query(query, set())
        if self.adapters.embeddings_url is None:
            return self._adapter_unconfigured("DOTWINDOW_API_EMBEDDINGS_URL", "embeddings")
        obj = _decode_json_body(body)
        if not isinstance(obj.get("model"), str) or not obj["model"].strip():
            _fail("Expected a non-empty model string.", "model")
        if "input" not in obj:
            _fail("Expected an embeddings input.", "input")
        return self._forward_loopback(
            self.adapters.embeddings_url,
            "/v1/embeddings",
            encode(obj),
            "application/json",
        )

    def _dispatch_audio(
        self,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
        content_type: str | None,
    ) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
        if len(seg) != 1 or seg[0] not in ("speech", "transcriptions", "translations"):
            raise missing()
        if method != "POST":
            raise ExtensionError(405, "method_not_allowed", "Use POST for audio endpoints.")
        _parse_query(query, set())
        if self.adapters.audio_url is None:
            return self._adapter_unconfigured("DOTWINDOW_API_AUDIO_URL", "audio")
        endpoint = "/v1/audio/" + seg[0]
        if seg[0] == "speech":
            obj = _decode_json_body(body)
            if not isinstance(obj.get("model"), str) or not obj["model"].strip():
                _fail("Expected a non-empty model string.", "model")
            if not isinstance(obj.get("input"), str) or not obj["input"]:
                _fail("Expected non-empty text input.", "input")
            if not isinstance(obj.get("voice"), str) or not obj["voice"].strip():
                _fail("Expected a voice string.", "voice")
            return self._forward_loopback(
                self.adapters.audio_url,
                endpoint,
                encode(obj),
                "application/json",
            )
        if not isinstance(body, (bytes, bytearray)) or not body:
            _fail("Expected multipart/form-data audio payload.", status=415, code="unsupported_media_type")
        if (
            not isinstance(content_type, str)
            or len(content_type) > 256
            or not content_type.isascii()
            or not content_type.isprintable()
            or not content_type.lower().startswith("multipart/form-data")
        ):
            _fail("Expected multipart/form-data Content-Type.", status=415, code="unsupported_media_type")
        return self._forward_loopback(
            self.adapters.audio_url,
            endpoint,
            bytes(body),
            content_type,
        )

    def _dispatch_moderations(
        self,
        method: str,
        seg: list[str],
        query: str,
        body: Any,
    ) -> tuple[int, dict[str, Any] | bytes, dict[str, str]]:
        if seg:
            raise missing()
        if method != "POST":
            raise ExtensionError(405, "method_not_allowed", "Use POST /v1/moderations.")
        _parse_query(query, set())

        if self.adapters.moderations_url is not None:
            obj = _decode_json_body(body)
            if "input" not in obj:
                _fail("Expected moderation input.", "input")
            return self._forward_loopback(
                self.adapters.moderations_url,
                "/v1/moderations",
                encode(obj),
                "application/json",
            )

        if not self.adapters.local_moderation:
            return self._adapter_unconfigured("DOTWINDOW_API_MODERATIONS_URL", "moderations")

        obj = _only(_decode_json_body(body), {"input", "model"})
        if "model" in obj and (
            not isinstance(obj["model"], str) or not 1 <= len(obj["model"]) <= 128
        ):
            _fail("Invalid moderation model.", "model")
        raw_input = obj.get("input")
        texts: list[str] = []
        if isinstance(raw_input, str):
            texts = [raw_input]
        elif isinstance(raw_input, list) and 1 <= len(raw_input) <= 32:
            if all(isinstance(x, str) for x in raw_input):
                texts = list(raw_input)
            elif all(isinstance(x, dict) for x in raw_input):
                combined: list[str] = []
                for item in raw_input:
                    kind = item.get("type")
                    if kind == "text" and isinstance(item.get("text"), str):
                        combined.append(item["text"])
                    else:
                        _fail(
                            "Local rules moderation only inspects text inputs.",
                            "input",
                            code="unsupported_parameter",
                        )
                texts = ["\n".join(combined)]
            else:
                _fail("Expected string or list of strings for moderation input.", "input")
        else:
            _fail("Expected non-empty moderation input (up to 32 items).", "input")

        if any(len(t.encode("utf-8")) > 256 * 1024 for t in texts):
            raise ExtensionError(413, "request_too_large", "Moderation input exceeds 256 KiB.", "input")

        return (
            200,
            {
                "id": "modr-" + uuid4().hex,
                "model": "dot-window-local-rules",
                "results": [_local_moderate_text(t) for t in texts],
            },
            {"X-DotWindow-Moderation": "local-rules"},
        )
