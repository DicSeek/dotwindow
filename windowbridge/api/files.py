"""Opt-in local Files storage. The caller must supply a verified opaque principal.

This backend never resolves client URLs or paths and does not send file contents
to a model. Blob encryption uses the same Windows-user DPAPI as local history.
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
from email import policy
from email.parser import BytesHeaderParser
from pathlib import PurePosixPath, PureWindowsPath
import re
import sqlite3
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from ..protect import ProtectionError, protect, unprotect

MAX_FILE = 4 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
MAX_COUNT = 128
MAX_MULTIPART = MAX_FILE + 16384
MAX_EXPIRES_AFTER = 30 * 86400
_BOUNDARY = re.compile(r"[0-9A-Za-z'()+_,./:=?-]{1,70}", re.ASCII)
_FILE_PATH = re.compile(r"/v1/files/(file_[0-9a-f]{32})(/content)?", re.ASCII)
PURPOSES = frozenset({"user_data", "vision"})


class FileError(ValueError):
    def __init__(self, message, *, status=400, code="invalid_file", param=None):
        super().__init__(message)
        self.status, self.code, self.param = status, code, param


def _not_found():
    return FileError("File not found.", status=404, code="file_not_found")


def _valid_name(filename):
    return (isinstance(filename, str) and 0 < len(filename) <= 255
            and filename not in {".", ".."} and ":" not in filename
            and PurePosixPath(filename).name == filename
            and PureWindowsPath(filename).name == filename
            and all(c.isprintable() for c in filename))


def _object(row):
    obj = {"object": "file", "id": row["id"], "bytes": row["bytes"],
           "created_at": row["created_at"], "filename": row["filename"],
           "purpose": row["purpose"], "status": "processed",
           "status_details": None}
    if "expires_at" in row.keys() and row["expires_at"] is not None:
        obj["expires_at"] = row["expires_at"]
    return obj


def _is_animated_webp(raw):
    pos = 12
    chunks = 0
    while pos + 8 <= len(raw) and chunks < 64:
        chunks += 1
        tag = raw[pos:pos + 4]
        n = int.from_bytes(raw[pos + 4:pos + 8], "little")
        end = pos + 8 + n
        if tag in (b"ANIM", b"ANMF"):
            return True
        if tag == b"VP8X" and pos + 9 <= len(raw) and (raw[pos + 8] & 0x02):
            return True
        if end > len(raw):
            return False
        pos = end + (n & 1)
    return False


def _is_animated_gif(raw):
    if len(raw) < 14 or not raw.endswith(b"\x3b"):
        return False
    pos = 13
    packed = raw[10]
    if packed & 0x80:
        pos += 3 * (1 << ((packed & 0x07) + 1))
    frames = 0
    steps = 0
    while pos < len(raw) and steps < 16384:
        steps += 1
        marker = raw[pos]
        pos += 1
        if marker == 0x3B:
            return False
        if marker == 0x2C:
            frames += 1
            if frames > 1:
                return True
            if pos + 10 > len(raw):
                return False
            ipacked = raw[pos + 8]
            pos += 9
            if ipacked & 0x80:
                pos += 3 * (1 << ((ipacked & 0x07) + 1))
            pos += 1
            while pos < len(raw) and steps < 16384:
                steps += 1
                sub_len = raw[pos]
                pos += 1
                if sub_len == 0:
                    break
                pos += sub_len
        elif marker == 0x21:
            if pos >= len(raw):
                return False
            label = raw[pos]
            pos += 1
            first = True
            while pos < len(raw) and steps < 16384:
                steps += 1
                sub_len = raw[pos]
                pos += 1
                if sub_len == 0:
                    break
                if label == 0xFF and first:
                    if raw[pos:pos + sub_len] in (b"NETSCAPE2.0", b"ANIMEXTS1.0"):
                        return True
                    first = False
                pos += sub_len
        else:
            return False
    return False


def _image_mime(raw, param):
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        if _is_animated_webp(raw):
            raise FileError("Animated WebP file images are not supported.", param=param)
        return "image/webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        if _is_animated_gif(raw):
            raise FileError("Animated GIF file images are not supported.", param=param)
        return "image/gif"
    raise FileError("Only PNG, JPEG, WebP and static GIF file images can be used as model input.", param=param)


class Files:
    def __init__(self, path, *, clock=time.time):
        self.path = path
        self.clock = clock
        with self._db(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS api_files (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, created_at INTEGER NOT NULL,
                    bytes INTEGER NOT NULL, filename TEXT NOT NULL, purpose TEXT NOT NULL,
                    blob BLOB NOT NULL, expires_at INTEGER
                )
            """)
            cols = {row["name"] for row in db.execute("PRAGMA table_info(api_files)")}
            if "expires_at" not in cols:
                db.execute("ALTER TABLE api_files ADD COLUMN expires_at INTEGER")
            db.execute("CREATE INDEX IF NOT EXISTS api_files_owner ON api_files(owner, created_at, id)")

    @contextmanager
    def _db(self, *, write=False):
        db = None
        try:
            db = sqlite3.connect(self.path, timeout=5)
            db.row_factory = sqlite3.Row
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            if write:
                db.commit()
        except (sqlite3.Error, ProtectionError) as err:
            raise FileError("Local file storage is unavailable.", status=503,
                            code="file_storage_unavailable") from err
        finally:
            if db is not None:
                db.close()

    @staticmethod
    def _owner(owner):
        if not isinstance(owner, str) or not owner or len(owner) > 128:
            raise FileError("An authenticated file owner is required.", status=401, code="invalid_api_key")
        return owner

    def create(self, owner, filename, purpose, contents, *, expires_after=None):
        self._owner(owner)
        if not _valid_name(filename):
            raise FileError("Invalid file name.", param="file")
        if not isinstance(purpose, str) or purpose not in PURPOSES:
            raise FileError("This local gateway supports only user_data and vision files.", param="purpose")
        if not isinstance(contents, bytes):
            raise FileError("File contents must be bytes.", param="file")
        if len(contents) > MAX_FILE:
            raise FileError("Local file exceeds 4 MiB.", status=413, code="file_too_large", param="file")
        if expires_after is not None and (type(expires_after) is not int or not 1 <= expires_after <= MAX_EXPIRES_AFTER):
            raise FileError("Invalid file expiration window.", param="expires_after[seconds]")
        file_id, now = "file_" + uuid.uuid4().hex, int(self.clock())
        expires_at = now + expires_after if expires_after is not None else None
        with self._db(write=True) as db:
            db.execute("DELETE FROM api_files WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            used, count = db.execute("SELECT COALESCE(SUM(bytes),0), COUNT(*) FROM api_files").fetchone()
            if used + len(contents) > MAX_TOTAL or count >= MAX_COUNT:
                raise FileError("Local file storage is full.", status=429, code="storage_limit")
            blob = protect(contents)
            db.execute(
                "INSERT INTO api_files (id, owner, created_at, bytes, filename, purpose, blob, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (file_id, owner, now, len(contents), filename, purpose, blob, expires_at),
            )
        obj = {"object": "file", "id": file_id, "bytes": len(contents),
               "created_at": now, "filename": filename, "purpose": purpose,
               "status": "processed", "status_details": None}
        if expires_at is not None:
            obj["expires_at"] = expires_at
        return obj

    def _get(self, db, owner, file_id, columns):
        self._owner(owner)
        if not isinstance(file_id, str) or len(file_id) > 80:
            raise _not_found()
        row = db.execute(
            "SELECT " + columns + " FROM api_files WHERE owner=? AND id=? "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (owner, file_id, int(self.clock())),
        ).fetchone()
        if row is None:
            raise _not_found()
        return row

    def get(self, owner, file_id):
        with self._db() as db:
            return _object(self._get(db, owner, file_id, "id, created_at, bytes, filename, purpose, expires_at"))

    def contents(self, owner, file_id):
        with self._db() as db:
            row = self._get(db, owner, file_id, "blob, bytes")
            raw = unprotect(row["blob"])
        if len(raw) != row["bytes"]:
            raise FileError("Invalid stored file.", status=500, code="storage_error")
        return raw

    def delete(self, owner, file_id):
        with self._db(write=True) as db:
            self._get(db, owner, file_id, "id")
            db.execute("DELETE FROM api_files WHERE owner=? AND id=?", (owner, file_id))
        return {"object": "file", "id": file_id, "deleted": True}

    def list(self, owner, *, purpose=None, after=None, order="desc", limit=20):
        self._owner(owner)
        if order not in ("asc", "desc") or type(limit) is not int or not 1 <= limit <= 100:
            raise FileError("Invalid list order or limit.")
        if purpose is not None and (not isinstance(purpose, str) or purpose not in PURPOSES):
            raise FileError("Unsupported file purpose.", param="purpose")
        comparator, direction = ("<", "DESC") if order == "desc" else (">", "ASC")
        filters, params = ["owner=?", "(expires_at IS NULL OR expires_at > ?)"], [owner, int(self.clock())]
        with self._db() as db:
            db.execute("BEGIN")
            if purpose is not None:
                filters.append("purpose=?")
                params.append(purpose)
            if after is not None:
                cursor = self._get(db, owner, after, "id, created_at, purpose")
                if purpose is not None and cursor["purpose"] != purpose:
                    raise _not_found()
                filters.append("(created_at, id) " + comparator + " (?,?)")
                params.extend((cursor["created_at"], cursor["id"]))
            sql = ("SELECT id, created_at, bytes, filename, purpose, expires_at FROM api_files WHERE "
                   + " AND ".join(filters) + " ORDER BY created_at " + direction + ", id "
                   + direction + " LIMIT ?")
            rows = [_object(row) for row in db.execute(sql, (*params, limit + 1))]
        page = rows[:limit]
        return {"object": "list", "data": page, "has_more": len(rows) > limit,
                "first_id": page[0]["id"] if page else None, "last_id": page[-1]["id"] if page else None}

    def dispatch(self, owner, method, path, body=None, content_type=None):
        target = urlsplit(path)
        if target.path == "/v1/files":
            if method == "POST":
                if target.query:
                    raise FileError("Unexpected upload query arguments.")
                filename, purpose, contents, expires_after = _multipart_fields(body, content_type)
                return 200, self.create(owner, filename, purpose, contents, expires_after=expires_after)
            if method == "GET":
                allowed = {"after", "purpose", "order", "limit"}
                try:
                    query = parse_qs(target.query, keep_blank_values=True, strict_parsing=True,
                                     max_num_fields=4)
                    if query.keys() - allowed or any(len(v) != 1 for v in query.values()):
                        raise ValueError
                    query = {key: values[0] for key, values in query.items()}
                    if "limit" in query:
                        if not re.fullmatch(r"[0-9]{1,3}", query["limit"]):
                            raise ValueError
                        query["limit"] = int(query["limit"])
                except ValueError as err:
                    raise FileError("Invalid Files query arguments.") from err
                return 200, self.list(owner, **query)
        if target.path.startswith("/v1/files/"):
            match = _FILE_PATH.fullmatch(target.path)
            if not match:
                raise _not_found()
            if target.query:
                raise FileError("Unexpected file query arguments.")
            if method == "GET":
                return 200, (self.contents if match[2] else self.get)(owner, match[1])
            if method == "DELETE" and not match[2]:
                return 200, self.delete(owner, match[1])
        return None

    def resolve_images(self, owner, obj, *, chat=False, allow_history=False):
        """Resolve bounded Responses or Chat file images without touching paths or remote URLs."""
        field = "messages" if chat else "input"
        rows = obj.get(field) if isinstance(obj, dict) else None
        if not isinstance(rows, list):
            return obj
        resolved, total, count = [], 0, 0
        for i, row in enumerate(rows):
            parts = row.get("content") if isinstance(row, dict) else None
            if not isinstance(parts, list):
                resolved.append(row)
                continue
            rewritten = []
            for part in parts:
                if not isinstance(part, dict):
                    rewritten.append(part)
                    continue
                if not chat:
                    if part.get("type") != "input_image" or "file_id" not in part:
                        rewritten.append(part)
                        continue
                    count += 1
                    if (row.get("role") != "user"
                            or (not allow_history and i != len(rows) - 1)
                            or count > 3
                            or set(part) - {"type", "file_id", "detail"}):
                        raise FileError(
                            "File images must be in user messages, at most three."
                            if allow_history
                            else "File images must be in the final user message, at most three.",
                            param="input",
                        )
                    raw = self.contents(owner, part["file_id"])
                    total += len(raw)
                    if len(raw) > 1024 * 1024 or total > 3 * 1024 * 1024:
                        raise FileError("File image exceeds the 1 MiB source limit.", status=413, param="input")
                    mime = _image_mime(raw, "input")
                    out_part = {k: v for k, v in part.items() if k != "file_id"}
                    out_part["image_url"] = "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
                    rewritten.append(out_part)
                    continue
                kind = part.get("type")
                if kind == "image_url" and isinstance(part.get("image_url"), dict) and "file_id" in part["image_url"]:
                    desc = part["image_url"]
                    count += 1
                    if (row.get("role") != "user"
                            or (not allow_history and i != len(rows) - 1)
                            or count > 3
                            or set(part) != {"type", "image_url"}
                            or set(desc) - {"file_id", "detail"}):
                        raise FileError("Invalid Chat file image reference.", param="messages")
                    raw = self.contents(owner, desc["file_id"])
                    total += len(raw)
                    if len(raw) > 1024 * 1024 or total > 3 * 1024 * 1024:
                        raise FileError("File image exceeds the 1 MiB source limit.", status=413, param="messages")
                    mime = _image_mime(raw, "messages")
                    out_desc = {k: v for k, v in desc.items() if k != "file_id"}
                    out_desc["url"] = "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")
                    rewritten.append({"type": "image_url", "image_url": out_desc})
                elif kind == "file" and isinstance(part.get("file"), dict) and part["file"].get("file_id") is not None:
                    spec = part["file"]
                    if set(part) != {"type", "file"} or set(spec) - {"file_id", "filename"}:
                        raise FileError("Invalid Chat file reference.", param="messages")
                    raw = self.contents(owner, spec["file_id"])
                    if raw.startswith(b"%PDF-"):
                        rewritten.append(part)
                        continue
                    count += 1
                    if (row.get("role") != "user"
                            or (not allow_history and i != len(rows) - 1)
                            or count > 3):
                        raise FileError(
                            "File images must be in user messages, at most three."
                            if allow_history
                            else "File images must be in the final user message, at most three.",
                            param="messages",
                        )
                    total += len(raw)
                    if len(raw) > 1024 * 1024 or total > 3 * 1024 * 1024:
                        raise FileError("File image exceeds the 1 MiB source limit.", status=413, param="messages")
                    mime = _image_mime(raw, "messages")
                    rewritten.append({
                        "type": "image_url",
                        "image_url": {"url": "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")},
                    })
                else:
                    rewritten.append(part)
            resolved.append(dict(row, content=rewritten))
        return dict(obj, **{field: resolved})


def _multipart_fields(body, content_type):
    if not isinstance(body, bytes) or len(body) > MAX_MULTIPART:
        raise FileError("Invalid or oversized upload.", status=413, code="file_too_large")
    if (not isinstance(content_type, str) or len(content_type) > 256
            or not content_type.isascii() or not content_type.isprintable()):
        raise FileError("Expected multipart/form-data.", status=415)
    parsed = BytesHeaderParser(policy=policy.default).parsebytes(
        b"Content-Type: " + content_type.encode() + b"\r\n\r\n")
    boundary = parsed.get_boundary()
    if parsed.get_content_type() != "multipart/form-data" or not _BOUNDARY.fullmatch(boundary or ""):
        raise FileError("Invalid multipart boundary.")
    head = b"--" + boundary.encode()
    if not body.startswith(head + b"\r\n"):
        raise FileError("Invalid multipart framing.")
    raw = body[len(head) + 2:]
    parts = raw.split(b"\r\n" + head, 5)
    if (len(parts) < 3 or len(parts) > 5
            or parts[-1] not in (b"--", b"--\r\n")
            or any(not p.startswith(b"\r\n") for p in parts[1:-1])):
        raise FileError("Upload must contain file, purpose, and optional expires_after fields.")
    allowed_fields = {"file", "purpose", "expires_after[anchor]", "expires_after[seconds]"}
    fields = {}
    for part in (parts[0], *(p[2:] for p in parts[1:-1])):
        hdr, sep, value = part.partition(b"\r\n\r\n")
        if not sep or len(hdr) > 4096:
            raise FileError("Invalid multipart headers.")
        msg = BytesHeaderParser(policy=policy.default).parsebytes(hdr + b"\r\n\r\n")
        dispositions = msg.get_all("Content-Disposition", [])
        if (msg.defects or len(dispositions) != 1 or dispositions[0].defects
                or msg.get_content_disposition() != "form-data"
                or set(key.lower() for key in msg.keys()) - {"content-disposition", "content-type"}):
            raise FileError("Invalid multipart disposition.")
        name = msg.get_param("name", header="content-disposition")
        if name not in allowed_fields or name in fields:
            raise FileError("Duplicate or unrecognized upload field.")
        filename = msg.get_filename()
        if name == "file":
            fields[name] = (filename, value)
        elif name == "purpose":
            if filename is not None or len(value) > 24:
                raise FileError("Invalid upload purpose.", param="purpose")
            fields[name] = value.decode("ascii", errors="replace")
        else:
            if filename is not None or len(value) > 24:
                raise FileError("Invalid upload expiration field.", param=name)
            try:
                fields[name] = value.decode("ascii")
            except UnicodeDecodeError as err:
                raise FileError("Invalid upload expiration field.", param=name) from err
    if "file" not in fields or "purpose" not in fields:
        raise FileError("Upload must contain file and purpose.")
    expires_after = None
    has_anchor = "expires_after[anchor]" in fields
    has_seconds = "expires_after[seconds]" in fields
    if has_anchor or has_seconds:
        if not (has_anchor and has_seconds):
            raise FileError("expires_after requires both anchor and seconds.", param="expires_after")
        if fields["expires_after[anchor]"] != "created_at":
            raise FileError("expires_after[anchor] must be created_at.", param="expires_after[anchor]")
        sec_str = fields["expires_after[seconds]"]
        if not re.fullmatch(r"[1-9][0-9]{0,7}", sec_str):
            raise FileError("expires_after[seconds] must be a positive integer.", param="expires_after[seconds]")
        expires_after = int(sec_str)
        if not 1 <= expires_after <= MAX_EXPIRES_AFTER:
            raise FileError("expires_after[seconds] exceeds the maximum retention window.", param="expires_after[seconds]")
    filename, contents = fields["file"]
    return filename, fields["purpose"], contents, expires_after


def _multipart(body, content_type):
    filename, purpose, contents, _expires_after = _multipart_fields(body, content_type)
    return filename, purpose, contents


