"""Explicit, authenticated Site capability check. No message or binding operations."""

from . import __version__
from .conversations import request


def check_worker():
    try:
        # The operation is independent of lane membership. Older Workers reject
        # it before processing a message because no generation is supplied.
        result = request("A", "capabilities")
    except FileNotFoundError:
        return False, "尚未配置私人站点。请先完成配对。"
    except ConnectionError as exc:
        status = exc.args[0] if exc.args else None
        if type(status) is int and status in (401, 403):
            return False, f"站点拒绝访问（HTTP {status}）。请核对站点权限、服务凭据和配对摘要，保留原配置。"
        if type(status) is int and 400 <= status <= 599:
            return False, f"站点返回 HTTP {status}，暂时无法确认部署版本。"
        return False, "站点连接失败，请稍后再试。"
    except Exception:
        # Never echo a URL, private response body, or underlying transport error.
        return False, "暂时无法检查站点。请核对网络和本机配对配置。"
    expected = {
        "apiTextVersion": 1, "replyPartsVersion": 1,
        "replyBatchVersion": 1, "maxBatchParts": 8, "maxBatchBytes": 32768, "cancelVersion": 1,
    }
    if isinstance(result, dict) and all(
        type(result.get(k)) is type(v) and result[k] == v for k, v in expected.items()
    ):
        worker_version = result.get("workerVersion")
        if worker_version == __version__:
            return True, f"站点版本 {__version__} 匹配，支持批量读取回复。"
        if worker_version == "1.3.2":
            return True, "站点版本 1.3.2 兼容，支持批量读取回复。"
    return False, "站点已响应，未确认当前版本的批量读取能力。请核对原站点的发布版本。"


if __name__ == "__main__":
    matched, message = check_worker()
    print(message)
    raise SystemExit(0 if matched else 1)
