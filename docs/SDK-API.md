# API 功能：Python SDK 文本接入

> **可选自动批准**　在启动命令的 API 模式参数后追加 `--api-auto-approve`，例如 `--responses-api-advanced --api-auto-approve`。本次进程会自动批准所有通过校验的 API 发送、函数调用下发和结果回传，窗口可在后台，须保持选中已验证的指定通道。持有本次令牌的本机程序均可触发这些操作，请只连接可信客户端。函数白名单和客户端权限仍生效。去掉此参数重启即可恢复下文所述的逐次审批。

DotWindow 把文本请求发给当前已验证的直连 Dot，不是 OpenAI 官方 API。**每次向 Dot 发送都要在本机桌面窗口里单独批准。** 模型名、令牌、客户端指令和历史记录都不能代替批准，也不授予工具权限。

## 启动

等现有任务结束，正常退出旧的 DotWindow。在源码目录打开一个临时 PowerShell：

~~~powershell
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
$env:DOTWINDOW_API_LANE = 'A' # 改成现有的、已验证的直连通道
$env:DOTWINDOW_API_TOKEN = (& $py -c "import secrets; print(secrets.token_urlsafe(32))")
Start-Process -FilePath $py -ArgumentList '-B','-m','windowbridge.workspace','--responses-api-sdk' -WorkingDirectory (Get-Location).Path
~~~

在新窗口选中同一个通道。客户端在同一个 PowerShell 里运行以继承本次令牌；不要显示、分享或写入配置，也不要把本机端口转发出去。此模式只监听 `http://127.0.0.1:8765/v1`，不接受浏览器请求。只选一个 API 启动参数，不能叠加；退出后不带 API 参数重启即可关闭监听，不影响聊天记录。

## OpenAI Python SDK

用装有 `openai` 的独立 Python 环境运行以下示例。先用无敏感内容的一句话试；在 DotWindow 里核对弹窗再批准。示例不使用官方 API 密钥，也不修改全局 SDK 配置。

~~~python
import os
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8765/v1",
    api_key=os.environ["DOTWINDOW_API_TOKEN"],
    max_retries=0,
    timeout=100.0,
)
first = client.responses.create(
    model="dot-window", input="请用一句话确认收到。", store=False,
)
print(first.output_text)
~~~

- **多轮：**下一次把有序的 `user`、`assistant` 文本和最后一条新 `user` 消息作为 `input` 数组重发。可带文本 `system`、`developer` 消息或本轮 `instructions`；这些仍是客户端数据。此模式不按响应 ID 查历史，不支持非空 `previous_response_id`。请用 `store=False`（或省略），这不会关闭 DotWindow 和 Dot 的既有聊天记录。
- **流式：**同一请求可加 `stream=True` 并迭代事件。Responses 以 `response.completed` 为成功，`response.failed`、异常或未收到完成事件都不算成功。全文到齐后才交付一个文本增量，没有逐 token 输出。单次等待最多 90 秒，断线后先检查桌面；已经批准的发送不能用断线撤销，不要自动重试。
- **兼容端点：**`client.models.list()` 和 `client.models.retrieve("dot-window")` 只列出或返回固定别名。`client.chat.completions.create(model="dot-window", messages=[{"role": "user", "content": "你好"}])` 支持单选项文本和缓冲式 SSE，不支持工具。
- **JSON 对象：**Responses 用 `text={"format":{"type":"json_object"}}`；Chat Completions 用 `response_format={"type":"json_object"}`。在提示里说明需要的对象字段。只校验回复确实是一个 JSON 对象，不保证字段匹配，不修补无效回复；不支持 JSON Schema 或 SDK 的严格结构化 `parse` 功能。

## Agents SDK：单轮纯文本

已验证 `openai-agents==0.28.0` 与 `openai==3.74.1`。仍用 `--responses-api-sdk`；显式连接本机，关闭追踪和客户端重试，不注册工具，不用服务端会话：

~~~python
import asyncio
import os
from agents import Agent, OpenAIResponsesModel, RunConfig, Runner, set_tracing_disabled
from openai import AsyncOpenAI

async def main():
    set_tracing_disabled(True)
    async with AsyncOpenAI(
        base_url="http://127.0.0.1:8765/v1",
        api_key=os.environ["DOTWINDOW_API_TOKEN"],
        max_retries=0,
        timeout=100.0,
    ) as client:
        agent = Agent(
            name="dotwindow-test",
            instructions="Answer in one short sentence. No tools.",
            model=OpenAIResponsesModel(model="dot-window", openai_client=client),
        )
        result = await Runner.run(
            agent, "请确认收到。", max_turns=1,
            run_config=RunConfig(tracing_disabled=True),
        )
        print(result.final_output)

asyncio.run(main())
~~~

## 可选：内存续轮（仅 Responses）

需要 `previous_response_id` 时，先退出 DotWindow，把启动参数换成 `--responses-api-sdk-memory`。默认仍不存；只有明确传 `store=True` 且请求成功才保存供续轮使用的文本历史与回复。在上例同一个 Python 客户端里：

~~~python
saved = client.responses.create(
    model="dot-window", input="记住这个测试代号：松树。", store=True,
)
follow_up = client.responses.create(
    model="dot-window", previous_response_id=saved.id,
    input="上一轮的代号是什么？", store=False,
)
print(follow_up.output_text)
~~~

两次发送分别审批。已有历史不用再作为本轮输入重发；旧的顶层 `instructions` 不继承，需要时在新请求里传入。用 `store=False` 可以接续有效记录，但这次的新回复不能再作为父响应使用。

关联最多有效 **5 分钟**，只匹配同一进程、已验证通道上仍是当前轮次的父回复；有新发送或通道重新绑定就不能沿旧 ID 分支。过期或未知 ID 返回 404，通道或轮次不匹配返回 409。适配器仅在 RAM 保留最多 16 条、共 192 KiB，旧记录可能提前被淘汰，没有历史的 GET 或 DELETE。重启清除内存记录；不删除正常聊天记录。完整请求仍受 12,000 UTF-8 字节限制；Chat Completions 在此模式下仍无状态。

## 已知限制与验证记录

- 完整文本（历史、指令和窗桥封装）上限 **12,000 UTF-8 字节**，不是 12,000 字或 token。超限明确拒绝，不截断、不拆发；请缩短输入或由客户端自行选择要重发的历史。
- 不支持图片、附件、工具调用或工具结果、托管搜索、用量数据，也不是后台无人值守接口。非空工具声明会被拒绝。固定工具试验使用其他模式，见 [CODEX-API.md](CODEX-API.md)。
- **SDK 模拟验收：**实际 OpenAI Python SDK 3.74.1 连接本机适配器，模拟桌面批准及 Dot 回复，验证了 Responses 文本、多轮、SSE、JSON 对象，模型查看，以及 Chat Completions 多轮和 SSE。也验证了错误令牌、拒绝批准及不支持的请求不会当成成功。内存模式单独验证了按 ID 续轮、顶层指令不继承和未知或不匹配的 ID 被拒绝。Agents SDK 的实际 `Runner` 也完成了单轮纯文本（模拟批准，一次测试通道发送）。这些 SDK 模式均未做真实 Dot 验收。
- **另一次真实 Codex 验收（2026-12-20）：**原版 Codex CLI 0.178.0 用隔离配置及独立的 `--responses-api-codex`，用户亲自在桌面批准；真实 Dot 返回测试文本，CLI 正常完成并以 0 退出。只验证了单轮文本，不代表 SDK、Codex 续轮或工具已在真实通道验收。

不连接真实 Dot 的基础回归可运行：

~~~powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p 'test_responses_sdk*.py'
~~~
