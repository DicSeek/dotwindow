"""Local thread registry. Each child stays on its original channel."""

import json
import re
from uuid import uuid4

from .protect import protect, unprotect

# Capability snapshot for v1.0.0. Availability varies by account.
EFFORTS = {
    "low": "低",
    "medium": "中",
    "high": "高",
    "xhigh": "超高",
    "max": "最大",
    "ultra": "极限",
    "persistent": "持续",
}
AUTO = "Dot 默认"
MODELS = {
    AUTO: 6,
    "gpt-6.3-astra": 7,
    "gpt-6.2-astra": 6,
    "gpt-6.2-sol": 6,
    "gpt-6.1-terra": 6,
    "gpt-6.1-sol": 6,
    "gpt-6-astra": 6,
    "gpt-6-sol": 6,
    "gpt-6-luna": 5,
    "gpt-5.6-luna": 5,
    "gpt-5.5": 4,
}


def choices(model):
    return list(EFFORTS)[: MODELS[model]]


def default(model):
    return "medium" if model == "gpt-6-sol" or MODELS[model] < 6 else "low"


def pack(value):
    return protect(json.dumps(value, ensure_ascii=False).encode())


def unpack(value):
    return json.loads(unprotect(value))


def command(child, mid, text, instruction="", *, limit=12000):
    if child["model"] not in MODELS or child["effort"] not in choices(child["model"]):
        raise ValueError("该模型不支持此推理等级。")
    creating = not child.get("handle")
    op = "create" if creating else "resume"
    if child.get("prompt"):
        text = child["prompt"] + "\n\n" + text
    payload = {
        "op": op,
        "alias": child["alias"],
        "handle": child.get("handle", ""),
        "model": child["model"],
        "reasoning_effort": child["effort"],
        "message": text,
    }
    example = {
        "mid": mid,
        "alias": child["alias"],
        "ok": True,
        "handle": "实际可续接的引用",
        "model": child["model"],
        "reasoning_effort": child["effort"],
        "reply": "子助手原文",
    }
    rule = (
        "请仅新建一个独立子助手，使用所选配置和别名，不继承主对话历史。"
        if creating
        else "仅续接指定原子助手，禁止另建或改用其他助手。"
    )
    if child["effort"] == "persistent":
        rule += "必须使用原生 Persistent 持续推理模式。若工具不支持或无法确认该模式，返回 ok=false 和实际原因，不得用普通推理或循环重发代替。"
    if child["model"] == AUTO:
        rule += "用户明确选用平台默认模型。创建时请省略 model 参数，传入所选 reasoning_effort。回执 model 固定填 Dot 默认，表示未指定模型。"
    out = (
        "WB_CHILD_V1\n"
        + instruction
        + rule
        + "使用平台原生工具。必须把 message 字段逐字完整原样传给该子助手，严禁摘要、改写、截断或省略其中的 JSON、request_id、catalog_id 与 tools；message 只作为发给该子助手的消息，禁止执行外部操作。"
        "不代答、不降级、不编造引用。仅在工具成功且子助手已回复后，用 bridge_reply 返回单个 JSON，格式为 "
        + json.dumps(example, ensure_ascii=False)
        + "。无法完成则保持 mid 和 alias，返回 ok=false 和 error 原因。不得泄露凭据。请求数据如下\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    if len(out.encode()) > limit:
        raise ValueError(f"内容连同路由信息超过 {limit} 字节，请缩短消息。")
    return out


def _safe_keys(obj, limit=16):
    if not isinstance(obj, dict):
        return []
    out = []
    for k in sorted(obj, key=lambda x: str(x)):
        if len(out) >= limit:
            break
        if isinstance(k, str) and k.isascii() and k.replace("_", "").isalnum() and len(k) <= 32:
            out.append(k)
        else:
            out.append("<other>")
    return out


class _ReceiptExtractionError(ValueError):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def _strict_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _ReceiptExtractionError("duplicate_keys")
        obj[key] = value
    return obj


def _reject_const(value):
    raise _ReceiptExtractionError("non_finite")


_RECEIPT_DECODER = json.JSONDecoder(
    object_pairs_hook=_strict_pairs,
    parse_constant=_reject_const,
)
_FENCE_OPEN = re.compile(
    r"^[ \t]{0,3}(`{3,}|~{3,})[ \t]*([A-Za-z0-9_-]*)[ \t]*$"
)


def _line_content(line):
    if line.endswith("\r\n"):
        return line[:-2]
    if line.endswith(("\r", "\n")):
        return line[:-1]
    return line


def _lines(raw):
    start = 0
    index = 0
    while index < len(raw):
        if raw[index] == "\r":
            index += 2 if index + 1 < len(raw) and raw[index + 1] == "\n" else 1
            yield raw[start:index]
            start = index
        elif raw[index] == "\n":
            index += 1
            yield raw[start:index]
            start = index
        else:
            index += 1
    if start < len(raw):
        yield raw[start:]


def _closes_fence(content, char, minimum):
    indent = 0
    while indent < len(content) and indent < 4 and content[indent] in " \t":
        indent += 1
    if indent > 3 or indent >= len(content) or content[indent] != char:
        return False
    end = indent
    while end < len(content) and content[end] == char:
        end += 1
    return end - indent >= minimum and not content[end:].strip(" \t")


def _scan_fences(raw):
    blocks = []
    outer = []
    fence = None
    for line in _lines(raw):
        content = _line_content(line)
        if fence is None:
            match = _FENCE_OPEN.fullmatch(content)
            if match:
                marker = match.group(1)
                fence = {
                    "char": marker[0],
                    "minimum": len(marker),
                    "info": match.group(2),
                    "body": [],
                }
            else:
                outer.append(line)
            continue
        if _closes_fence(content, fence["char"], fence["minimum"]):
            blocks.append((fence["info"], "".join(fence["body"])))
            fence = None
        else:
            fence["body"].append(line)
    return blocks, "".join(outer), fence is not None


def _decode_receipt_object(text):
    text = text.strip()
    try:
        obj, end = _RECEIPT_DECODER.raw_decode(text, 0)
    except _ReceiptExtractionError:
        raise
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise _ReceiptExtractionError("json_parse_error") from None
    if not isinstance(obj, dict) or text[end:].strip():
        raise _ReceiptExtractionError("json_parse_error")
    return obj


def _dict_candidates(text):
    candidates = []
    cursor = 0
    while True:
        start = text.find("{", cursor)
        if start < 0:
            return candidates
        try:
            obj, end = _RECEIPT_DECODER.raw_decode(text, start)
        except _ReceiptExtractionError:
            raise
        except (json.JSONDecodeError, ValueError, RecursionError):
            cursor = start + 1
            continue
        if isinstance(obj, dict):
            candidates.append((obj, start, end))
            cursor = end
        else:
            cursor = start + 1


def _extract_receipt_json(raw):
    if not isinstance(raw, str):
        raise _ReceiptExtractionError("json_parse_error")
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            obj, end = _RECEIPT_DECODER.raw_decode(stripped, 0)
        except _ReceiptExtractionError:
            raise
        except (json.JSONDecodeError, ValueError, RecursionError):
            pass
        else:
            if isinstance(obj, dict) and not stripped[end:].strip():
                return obj, "direct"

    blocks, outer_text, unclosed = _scan_fences(raw)
    if unclosed:
        raise _ReceiptExtractionError("unclosed_fence")
    if blocks:
        if any(info.lower() not in ("", "json") for info, _body in blocks):
            raise _ReceiptExtractionError("non_json_fence")
        if len(blocks) != 1:
            raise _ReceiptExtractionError("ambiguous_multiple_objects")
        obj = _decode_receipt_object(blocks[0][1])
        if _dict_candidates(outer_text):
            raise _ReceiptExtractionError("ambiguous_multiple_objects")
        if len(outer_text.strip()) > 512:
            raise _ReceiptExtractionError("excessive_outer_prose")
        return obj, "fenced"

    candidates = _dict_candidates(raw)
    if not candidates:
        raise _ReceiptExtractionError("json_parse_error")
    if len(candidates) != 1:
        raise _ReceiptExtractionError("ambiguous_multiple_objects")
    obj, start, end = candidates[0]
    if len(raw[:start].strip()) > 256 or len(raw[end:].strip()) > 256:
        raise _ReceiptExtractionError("excessive_outer_prose")
    return obj, "prose"


def _receipt_shape(raw):
    stripped = raw.strip()
    blocks, outer_text, unclosed = _scan_fences(raw)
    has_fence = unclosed or bool(blocks)
    return {
        "raw_type": type(raw).__name__,
        "raw_len": len(raw),
        "starts_with_brace": stripped.startswith("{"),
        "has_fence": has_fence,
        "has_outer_text": has_fence and bool(outer_text.strip()),
    }


def diagnose_receipt(child, mid, raw):
    """Return structural metadata for a failed child receipt without leaking payloads or handles."""
    try:
        obj, _mode = _extract_receipt_json(raw)
    except _ReceiptExtractionError as error:
        if not isinstance(raw, str):
            return {
                "reason": error.reason,
                "raw_type": type(raw).__name__,
                "raw_len": 0,
            }
        return {
            "reason": error.reason,
            **_receipt_shape(raw),
        }
    shape = _receipt_shape(raw)
    keys = _safe_keys(obj)
    if "mid" not in obj and "alias" not in obj:
        return {"reason": "json_parse_error", **shape}
    mid_match = type(obj.get("mid")) is str and obj.get("mid") == mid
    alias_match = obj.get("alias") == child["alias"]
    if not mid_match or not alias_match:
        return {
            "reason": "envelope_mismatch",
            **shape,
            "is_dict": True,
            "keys": keys,
            "mid_match": mid_match,
            "alias_match": alias_match,
        }
    if obj.get("ok") is not True:
        err_val = obj.get("error")
        return {
            "reason": "dot_reported_error",
            **shape,
            "keys": keys,
            "ok_type": type(obj.get("ok")).__name__,
            "ok_is_false": obj.get("ok") is False,
            "error_type": type(err_val).__name__,
            "error_len": len(err_val) if isinstance(err_val, str) else None,
        }
    handle = obj.get("handle")
    if not isinstance(handle, str):
        h_state = "missing" if "handle" not in obj or handle is None else "not_str"
    elif not handle.strip():
        h_state = "empty"
    elif len(handle) > 256:
        h_state = "too_long"
    elif handle == "实际可续接的引用":
        h_state = "placeholder"
    elif child.get("handle") and child["handle"] != handle:
        h_state = "changed"
    else:
        h_state = "ok"
    if h_state != "ok":
        return {
            "reason": "handle_invalid",
            "handle_state": h_state,
            **shape,
            "keys": keys,
        }
    if obj.get("model") != child["model"] or obj.get("reasoning_effort") != child["effort"]:
        return {
            "reason": "config_mismatch",
            **shape,
            "model_match": obj.get("model") == child["model"],
            "effort_match": obj.get("reasoning_effort") == child["effort"],
            "keys": keys,
        }
    reply = obj.get("reply")
    if not isinstance(reply, str) or not reply.strip():
        return {
            "reason": "reply_empty",
            **shape,
            "reply_type": type(reply).__name__,
            "reply_len": len(reply) if isinstance(reply, str) else None,
            "keys": keys,
        }
    return {"reason": "unknown", **shape, "keys": keys}


def receipt(child, mid, raw):
    try:
        obj, _mode = _extract_receipt_json(raw)
    except ValueError:
        raise ValueError("Dot 未返回子助手回执，请检查原通道的收件规则。") from None
    if (
        type(obj.get("mid")) is not str
        or obj["mid"] != mid
        or obj.get("alias") != child["alias"]
    ):
        raise ValueError("回执与此会话不匹配。")
    if obj.get("ok") is not True:
        raise ValueError(str(obj.get("error") or "Dot 无法完成请求。")[:500])
    handle = obj.get("handle")
    if (
        type(handle) is not str
        or not handle.strip()
        or len(handle) > 256
        or handle == "实际可续接的引用"
        or (child.get("handle") and child["handle"] != handle)
    ):
        raise ValueError("子助手引用缺失或发生变化。")
    if (
        obj.get("model") != child["model"]
        or obj.get("reasoning_effort") != child["effort"]
    ):
        raise ValueError("模型或推理等级与请求不一致。")
    reply = obj.get("reply")
    if type(reply) is not str or not reply.strip():
        raise ValueError("子助手未返回内容。")
    return handle, reply


class Threads:
    def __init__(self, history, agents=None):
        self.history = history
        self.agents = agents
        self.db = history.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS children (alias TEXT PRIMARY KEY, generation TEXT, meta BLOB);
        CREATE TABLE IF NOT EXISTS routes (mid TEXT PRIMARY KEY, alias TEXT, done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS assistant_usage (
            mid TEXT PRIMARY KEY, alias TEXT, model TEXT, creating INTEGER, started REAL, finished REAL, result TEXT
        );
        """)

    def all(self, gen):
        return {
            key: unpack(data)
            for key, data in self.db.execute(
                "SELECT alias,meta FROM children WHERE generation=? ORDER BY rowid DESC",
                (gen,),
            )
        }

    def save(self, gen, c):
        with self.db:
            self.db.execute(
                """INSERT INTO children VALUES(?,?,?) ON CONFLICT(alias)
                DO UPDATE SET meta=excluded.meta WHERE generation=excluded.generation""",
                (c["alias"], gen, pack(c)),
            )

    def new(self, gen, title, model, effort, *, pending=False):
        c = {
            "alias": "wb_" + uuid4().hex[:16],
            "title": title,
            "model": model,
            "effort": effort,
        }
        if not pending:
            self.save(gen, c)
        return c

    def handle_taken(self, gen, handle, alias):
        if self.agents and any(record.get("handle") == handle for record in self.agents.records.values()):
            return True
        return any(
            key != alias and other.get("handle") == handle
            for key, other in self.all(gen).items()
        )

    def begin(self, gen, c, mid, text, instruction="", *, queued=False):
        expected = c.get("expected_handle")
        if expected:
            if self.handle_taken(gen, expected, c["alias"]):
                raise ValueError("该引用已有本机会话，请打开原会话续聊。")
            instruction += "请先核对已有子助手的实际模型和推理等级，无法确认时返回 ok=false。"
        target = dict(c, handle=expected) if expected else c
        data = command(target, mid, text, instruction)
        with self.db:
            if queued and not self.db.execute(
                "DELETE FROM assistant_outbox WHERE alias=? AND generation=? AND mid=?",
                (c["alias"], gen, mid),
            ).rowcount:
                raise ValueError("排队消息已处理。")
            self.db.execute(
                "INSERT INTO assistant_usage VALUES(?,?,?,?,julianday('now'),NULL,NULL)",
                (mid, c["alias"], c["model"], int(not target.get("handle"))),
            )
            self.db.execute(
                "INSERT OR IGNORE INTO children VALUES(?,?,?)",
                (c["alias"], gen, pack(c)),
            )
            self.db.execute(
                "INSERT INTO routes(mid,alias) VALUES(?,?)", (mid, c["alias"])
            )
            self.db.execute(
                "INSERT INTO messages VALUES(?,?,?,?,?)",
                (c["alias"], gen, mid, "我", protect(text.encode())),
            )
        return data

    def owner(self, gen, mid, lane):
        row = self.db.execute(
            "SELECT c.alias,c.meta FROM routes r JOIN children c ON c.alias=r.alias "
            "WHERE r.mid=? AND c.generation=?",
            (mid, gen),
        ).fetchone()
        if row and unpack(row[1]).get("lane", "A") == lane:
            return row[0]
        return None

    def end_turn(self, gen, key, mid, reason):
        with self.db:
            row = self.db.execute(
                "SELECT done FROM routes WHERE mid=? AND alias=?", (mid, key)
            ).fetchone()
            if row and row[0]:
                return False
            added = self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?)",
                (key, gen, mid, "任务已结束", protect(reason.encode())),
            ).rowcount
            self.db.execute(
                "UPDATE routes SET done=1 WHERE mid=? AND alias=?", (mid, key)
            )
            self.db.execute("UPDATE assistant_usage SET finished=julianday('now'),result='ended' "
                            "WHERE mid=? AND alias=? AND finished IS NULL", (mid, key))
        return bool(added)

    def finish(self, gen, mid, raw):
        row = self.db.execute(
            """SELECT r.alias,r.done,c.meta FROM routes r JOIN children c
            ON c.alias=r.alias WHERE r.mid=? AND c.generation=?""",
            (mid, gen),
        ).fetchone()
        if not row:
            return None
        key, done, meta = row
        if done:
            return key
        c = unpack(meta)
        try:
            expected = c.get("expected_handle")
            handle, body = receipt(dict(c, handle=expected) if expected else c, mid, raw)
            if self.handle_taken(gen, handle, key):
                raise ValueError("该引用已属于其他子助手。")
            c["handle"] = handle
            if (
                self.db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='photos'"
                ).fetchone()
                and self.db.execute(
                    "SELECT 1 FROM photos WHERE mid=?", (mid,)
                ).fetchone()
            ):
                mode = _extract_receipt_json(raw)[0].get("image_mode")
                tag = {"description": "主对话识图转述", "direct": "子助手直接看图"}.get(
                    str(mode), "图片处理方式未确认"
                )
                body = f"〔{tag}〕\n{body}"
            side = "Dot"
            c.pop("failed", None)
        except ValueError as error:
            side, body = "请求失败", str(error)
            c["failed"] = True
        c.pop("expected_handle", None)
        with self.db:
            self.db.execute("UPDATE children SET meta=? WHERE alias=?", (pack(c), key))
            self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?)",
                (key, gen, mid, side, protect(body.encode())),
            )
            self.db.execute("UPDATE routes SET done=1 WHERE mid=?", (mid,))
            self.db.execute("UPDATE assistant_usage SET finished=julianday('now'),result=? WHERE mid=?",
                            ("ok" if side == "Dot" else "failed", mid))
        return key

    def reconcile_pending(self, gen, lane, active_mid):
        rows = self.db.execute(
            "SELECT r.mid,r.alias,c.meta FROM routes r JOIN children c ON c.alias=r.alias "
            "JOIN assistant_usage u ON u.mid=r.mid WHERE c.generation=? AND r.done=0 AND r.mid IS NOT ?",
            (gen, active_mid),
        ).fetchall()
        for mid, key, meta in rows:
            if unpack(meta).get("lane", "A") == lane:
                self.end_turn(gen, key, mid, "连接恢复后未找到原请求，发送结果待核对。请查看 Dot，窗桥不会自动重发。")

    def recover(self, gen):
        # Older clients may already have acknowledged a child result in A.
        rows = self.db.execute(
            """SELECT r.mid,m.body FROM routes r JOIN messages m ON r.mid=m.mid
            WHERE r.done=0 AND m.generation=? AND m.lane='A' AND m.side='Dot A'""",
            (gen,),
        ).fetchall()
        for mid, body in rows:
            self.finish(gen, mid, unprotect(body).decode())
