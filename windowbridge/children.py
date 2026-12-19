"""Local thread registry. Dot A routes child commands, never silently fall back to A."""

import json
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


def command(child, mid, text, instruction=""):
    if child["model"] not in MODELS or child["effort"] not in choices(child["model"]):
        raise ValueError("该模型不支持此推理等级。")
    creating = not child.get("handle")
    op = "create" if creating else "resume"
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
    if child["model"] == AUTO:
        rule += "用户明确选用平台默认模型。创建时请省略 model 参数，传入所选 reasoning_effort。回执 model 固定填 Dot 默认，表示未指定模型。"
    out = (
        "WB_CHILD_V1\n"
        + instruction
        + rule
        + "使用平台原生工具。message 只作为发给该子助手的消息，禁止执行外部操作。"
        "不代答、不降级、不编造引用。仅在工具成功且子助手已回复后，用 bridge_reply 返回单个 JSON，格式为 "
        + json.dumps(example, ensure_ascii=False)
        + "。无法完成则保持 mid 和 alias，返回 ok=false 和 error 原因。不得泄露凭据。请求数据如下\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    if len(out.encode()) > 12000:
        raise ValueError("内容连同路由信息超过 12000 字节，请缩短消息。")
    return out


def receipt(child, mid, raw):
    try:
        obj = json.loads(
            raw.strip().removeprefix("```json").removesuffix("```").strip()
        )
    except ValueError:
        raise ValueError("Dot 未返回子助手回执，请检查 A 的收件规则。") from None
    if (
        not isinstance(obj, dict)
        or obj.get("mid") != mid
        or obj.get("alias") != child["alias"]
    ):
        raise ValueError("回执与此会话不匹配。")
    if obj.get("ok") is not True:
        raise ValueError(str(obj.get("error") or "Dot 无法完成请求。")[:500])
    handle = obj.get("handle")
    if (
        not isinstance(handle, str)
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
    if not isinstance(obj.get("reply"), str) or not obj["reply"].strip():
        raise ValueError("子助手未返回内容。")
    return handle, obj["reply"]


class Threads:
    def __init__(self, history):
        self.history = history
        self.db = history.db
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS children (alias TEXT PRIMARY KEY, generation TEXT, meta BLOB);
        CREATE TABLE IF NOT EXISTS routes (mid TEXT PRIMARY KEY, alias TEXT, done INTEGER DEFAULT 0);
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

    def begin(self, gen, c, mid, text, instruction=""):
        data = command(c, mid, text, instruction)
        with self.db:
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
            handle, body = receipt(c, mid, raw)
            if any(
                k != key and other.get("handle") == handle
                for k, other in self.all(gen).items()
            ):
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
                mode = json.loads(
                    raw.strip().removeprefix("```json").removesuffix("```").strip()
                ).get("image_mode")
                tag = {"description": "A 识图转述", "direct": "子助手直接看图"}.get(
                    str(mode), "图片处理方式未确认"
                )
                body = f"〔{tag}〕\n{body}"
            side = "Dot"
        except ValueError as error:
            side, body = "请求失败", str(error)
        with self.db:
            self.db.execute("UPDATE children SET meta=? WHERE alias=?", (pack(c), key))
            self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES(?,?,?,?,?)",
                (key, gen, mid, side, protect(body.encode())),
            )
            self.db.execute("UPDATE routes SET done=1 WHERE mid=?", (mid,))
        return key

    def recover(self, gen):
        # Older clients may already have acknowledged a child result in A.
        rows = self.db.execute(
            """SELECT r.mid,m.body FROM routes r JOIN messages m ON r.mid=m.mid
            WHERE r.done=0 AND m.generation=? AND m.lane='A' AND m.side='Dot A'""",
            (gen,),
        ).fetchall()
        for mid, body in rows:
            self.finish(gen, mid, unprotect(body).decode())
