# API 功能

> **可选自动批准**　在启动命令的 API 模式参数后追加 `--api-auto-approve`，例如 `--responses-api-advanced --api-auto-approve`。本次进程会自动批准所有通过校验的 API 发送、函数调用下发和结果回传，窗口可在后台，须保持选中已验证的指定通道。持有本次令牌的本机程序均可触发这些操作，请只连接可信客户端。函数白名单和客户端权限仍生效。去掉此参数重启即可恢复下文所述的逐次审批。

DotWindow 的本机 Responses 接口把请求交给当前已验证的直连通道，不会另外调用模型服务。**每次向 Dot 发送消息，都要在打开的 DotWindow 桌面窗口中单独批准。** 令牌、兼容模式和上一轮的批准都不能代替这一步。

## 启动与回退（源码版）

先退出正在运行的 DotWindow。在源码目录打开 PowerShell，选择已配置并验证的直连通道，用装有 PySide6 的项目环境启动：

```powershell
$env:DOTWINDOW_API_LANE = 'A' # 改为你已验证的直连通道
$env:DOTWINDOW_API_TOKEN = (.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(32))")
.\.venv\Scripts\python.exe -B -m windowbridge.workspace --responses-api
```

启动参数四选一，不要叠加：

| 参数 | 可以用它做什么 |
| --- | --- |
| `--responses-api` | 原有文本模式：单条用户文本，返回一份 JSON；不接受流式或工具请求。 |
| `--responses-api-compat` | 在上面命令的最后一行替换参数。额外支持缓冲式 SSE 和一个无副作用的客户端测试函数，不是完整的 OpenAI API。 |
| `--responses-api-codex` | 原版 Codex 的可选文本配置；含会话重播与缓冲式 SSE。[隔离配置与限制](CODEX-API.md)。 |
| `--responses-api-codex-fixture` | 仅针对随仓库的固定 MCP 的默认关闭试验，不能用于通用工具。[试验说明](CODEX-API.md)。 |

**回退：**退出 DotWindow，用 `--responses-api` 重新启动，即恢复原有文本模式；不带任何 API 参数正常启动则不开放 API。无需删除通道或聊天记录。

## 文本请求

只监听本机 `http://127.0.0.1:8765/v1`，仅接受非浏览器客户端。客户端须提供本次启动的 Bearer 令牌；不要公开端口、分享令牌或把令牌写进示例。保持对应的直连通道在前台，核对桌面弹窗中的请求再批准。

- `GET /v1/models` 返回固定别名 `dot-window`，不是可选模型清单。
- `POST /v1/responses` 的最小请求为 `{"model":"dot-window","input":"你好"}`。也可用单条 `user` 文本消息；`store` 只能省略或为 `false`。
- 兼容模式可加 `"stream":true`。收到 `response.created` 只表示请求开始，不表示桌面已批准。Dot 返回全文后，适配器才在一个 `response.output_text.delta` 中交付全文。以 `response.completed` 为成功；流已开始后若被拒绝、超时或桥接中断，会以 `response.failed` 报告（连接仍可写时）。只看到 HTTP 200 或断流不算成功。
- 单次请求最多等待 90 秒。批准前断开或超时不会授权发送；批准后断开并不撤销已发送的消息。先检查桌面状态，不要自动重试。

## 单个测试函数（仅兼容模式）

这条路径只用于验证客户端的函数调用往返。两轮请求都要携带同一个 `X-DotWindow-Session` 请求头（32 位小写十六进制字符串）和本地 Bearer 令牌。

第一轮发送单条用户文本，且必须明确选择下面这个函数。测试函数只有一个合法参数，没有文件、网络或命令执行能力：

```json
{
  "model": "dot-window",
  "input": "请求一次测试函数调用。",
  "tools": [{
    "type": "function",
    "name": "dotwindow_fixture",
    "strict": true,
    "parameters": {
      "type": "object",
      "properties": {"value": {"type": "string", "enum": ["fixture"]}},
      "required": ["value"],
      "additionalProperties": false
    }
  }],
  "tool_choice": {"type": "function", "name": "dotwindow_fixture"},
  "parallel_tool_calls": false
}
```

桌面批准后，只有本轮 Dot 回复的专用结构、请求标识、函数名和参数都匹配，才会返回 `function_call`；普通文本或代码块不会被当成调用。DotWindow 不执行函数。测试客户端检查调用后，自行返回固定文本 `fixture-ok`。

第二轮把下面的占位符换成**第一轮实际返回**的 `id` 和 `output[0].call_id`，不要重复声明工具。该请求还须在桌面重新批准，最终答复是普通文本：

```json
{
  "model": "dot-window",
  "previous_response_id": "<第一轮响应的 id>",
  "input": [{
    "type": "function_call_output",
    "call_id": "<第一轮调用的 call_id>",
    "output": "fixture-ok"
  }]
}
```

续轮关联只在内存中保留，最长五分钟；只对原会话和仍匹配的直连轮次有效。匹配的续轮一经受理就不能重放，即使随后拒绝或断线。错 ID、过期、通道已变或重复提交都不能授权新的发送。

## 验证到了哪一步

- **真实 Codex CLI → 本机模拟服务：** Windows 上的 Codex CLI 0.178.0 能显示模拟服务的 Responses SSE 文本。这只验证了客户端能读事件。所测 CLI 仍发送额外的开发者消息、内置工具和自动工具选择；本接口会明确拒绝，而不是悄悄删掉它们后转发。**目前不能把原版 CLI 直接接上当作可用。**
- **本机 HTTP → 模拟桌面/通道：** `tests/test_responses_api.py` 和 `tests/test_responses_proposal.py` 覆盖原有文本接口、SSE、批准与拒绝，以及固定函数的调用和续轮。测试中的桌面决定、Dot 回复和客户端结果是模拟值，不是人工验收。
- **尚未证实：**真实 Codex CLI → 桌面人工批准 → 当前 Dot → CLI 的文本或工具往返。其他客户端也只支持上述明确列出的请求，不支持任意角色、多消息历史、托管工具或自动执行。

`store:false` 表示适配器不提供响应历史查询；不会关闭原有 DotWindow 和 Dot 的聊天记录。已批准的文本（包括测试函数声明和结果）及 Dot 的回复仍可能出现在正常聊天记录中。通道订阅、Dot 权限和速率限制不变。