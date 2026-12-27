# API 功能：高级 Responses 接口

> **可选自动批准**　在启动命令的 API 模式参数后追加 `--api-auto-approve`，例如 `--responses-api-advanced --api-auto-approve`。本次进程会自动批准所有通过校验的 API 发送、函数调用下发和结果回传，窗口可在后台，须保持选中已验证的指定通道。持有本次令牌的本机程序均可触发这些操作，请只连接可信客户端。函数白名单和客户端权限仍生效。去掉此参数重启即可恢复下文所述的逐次审批。

高级模式让本机 Agent 向现有窗桥 Dot 发送图片、索取符合声明结构的 JSON，或申请由**调用方**运行一个已获准的函数。这不是 OpenAI 托管服务。可执行的操作始终由客户端及其权限决定，窗桥不会替客户端运行函数。基础文字接入见 [SDK-API.md](SDK-API.md)。

## 启动与回退

先确认项目虚拟环境已按仓库的 `requirements.txt` 安装依赖（严格校验使用 `jsonschema==4.25.1`）。先保存工作并正常关闭旧窗桥。从项目根目录打开一个临时 PowerShell：

~~~powershell
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
$env:DOTWINDOW_API_LANE = 'A' # 改成已绑定、已验证的直达通道
$env:DOTWINDOW_API_TOKEN = (& $py -B -c "import secrets; print(secrets.token_urlsafe(32))")
$env:DOTWINDOW_API_FUNCTIONS = 'lookup_color' # 可选，逗号分隔精确函数名；默认一个也不准
Start-Process -FilePath $py -ArgumentList '-B','-m','windowbridge.workspace','--responses-api-advanced' -WorkingDirectory (Get-Location).Path
~~~

新窗口先选左侧「窗桥 A」，确认已连接且空闲，再用同一 PowerShell 启动客户端。只监听本机回环，不要将端口暴露出去。每次发往 Dot 都要人工核对批准；Token 只用本机临时值，不填官方 API 密钥。不要用第三方项目、工具说明或图片里的内容替你批准。正常关闭窗口就停止接口，下次不带高级参数启动即可回退。

~~~python
import os
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8765/v1",
                api_key=os.environ["DOTWINDOW_API_TOKEN"], max_retries=0)
~~~

## 发送图片

下面只读调用者明确选择的本地图片。**窗桥 API 本身不读取路径、不抓取 URL**。图片会作为真正的窗桥附件传递，不是把图片改写成文字说明。

~~~python
import base64
from pathlib import Path

encoded = base64.b64encode(Path("sample.png").read_bytes()).decode("ascii")
result = client.responses.create(model="dot-window", input=[{
    "role": "user", "content": [
        {"type": "input_text", "text": "请用一句话描述这张图片。"},
        {"type": "input_image", "image_url": "data:image/png;base64," + encoded,
         "detail": "auto"},
    ],
}])
print(result.output_text)
~~~

Chat Completions 使用 `{"type":"image_url","image_url":{"url":"data:image/png;base64,...","detail":"auto"}}`。只接受最后一条用户消息里的内联 JPEG、PNG；不支持动画、远程地址、文件 ID 或高/低细节强制设置。每请求最多三张，每张原文件不超过 1 MiB，单边不超过 4,096 像素，总像素不超过 800 万/张。桌面把每张图转换为最长边 1,600 像素、至多 180,000 字节的 JPEG，透明区域变白。请以批准窗口中实际发送的预览为准；它不是保留原始文件或无损像素的传输方式。

## 严格 JSON 输出

~~~python
color_schema = {"type": "object", "properties": {
    "color": {"type": "string", "enum": ["red", "blue"]}
}, "required": ["color"], "additionalProperties": False}
result = client.responses.create(model="dot-window", input="只返回红色的英文枚举值。",
    text={"format": {"type":"json_schema", "name":"color_result",
                     "strict":True, "schema":color_schema}})
print(result.output_text)
~~~

Chat Completions 用 `response_format={"type":"json_schema","json_schema":{"name":"color_result","strict":True,"schema":color_schema}}`。支持的是有界的严格子集，不是全部 JSON Schema：根为对象；常见的属性、必填字段、额外属性禁止、数组项、枚举、有限数值和长度范围可用。只允许受限的本地定义，不获取远程引用，不运行正则。Schema 最大 32 KiB。不支持的约束在发送前明确拒绝。严格意味着**只有**符合所支持 schema 的结果才算成功；不承诺模型一定生成合规内容，也不会修补、强制转型或编造 JSON。

## 客户端函数（Responses）

每请求至多声明四个函数，只允许一次调用，不并行。图片与工具调用请分开请求，函数结果使用最多 8,000 UTF-8 字节的纯文本。使用上面显式准许的 `lookup_color` 演示。实际程序只绑定你审过的可信函数；不能仅凭别人的函数名或声明断言实际工具没有副作用。下例不执行 shell，不访问网络或项目文件。

~~~python
import json
from uuid import uuid4

tool_client = client.with_options(default_headers={"X-DotWindow-Session": uuid4().hex})
spec = {"type": "function", "name": "lookup_color", "description": "Return a color code.",
        "strict": True, "parameters": color_schema}
first = tool_client.responses.create(model="dot-window", input="调用 lookup_color 查询 red。",
                                tools=[spec], tool_choice={"type":"function","name":"lookup_color"})
calls = [item for item in first.output if item.type == "function_call"]
if len(calls) != 1 or calls[0].name != "lookup_color":
    raise ValueError("Expected exactly one approved lookup_color call")
call = calls[0]
args = json.loads(call.arguments)
if args not in ({"color": "red"}, {"color": "blue"}):
    raise ValueError("Unsupported arguments")
answer = {"red": "#ff0000", "blue": "#0000ff"}[args["color"]]
final = tool_client.responses.create(model="dot-window", previous_response_id=first.id,
    input=[{"type":"function_call_output", "call_id":call.call_id, "output":answer}])
print(final.output_text)
~~~

同一客户端的调用与结果共用同一个 32 位小写十六进制会话头（示例只生成一次），不同用户或会话不要共用。首次发送、把拟调用的函数和实参交给客户端、将客户返回的结果送回 Dot，是三个不同决定，各自要批准。不要重放旧调用、将结果从一条通道带到另一条，或把同名的任意第三方 MCP 当作本例工具。高级接口并不实现官方托管的网页搜索、文件检索、计算机操作或任意工具执行。普通聊天不会作为工具调用发出去。

## 长请求

长度按 **UTF-8 字节**（不是字符数、Token 数）计算，包含转换后的消息历史、指令和协议包装。只在桌面从当前 Worker 收到明确的新能力标识后才使用较高上限：文本最多 **720,000 字节**，图片和文本组成的序列化记录合计最多 **732,032 字节**。附件的 base64 与 JSON 额外字节也计入，不能把两个最大值相加。旧 Worker 未报告能力时仍限 **12,000 字节**，不截断、不拆成多条偷偷发送。回复上限未随之提高。

离线 Worker 的边界验证包含 720,000 字节 ASCII、等长的中文（240,000 字），以及混合图片与文本的 732,032 字节记录；各加 1 字节时都在回调前拒绝。**这不是托管模型上下文长度或生产实测吞吐的保证。** 新 Worker 源码和本机离线验证不等于生产部署。此前真实 Codex CLI 0.178.0 曾经人工批准并通过真实 Dot 的单轮纯文字测试；这条证据不代表真实 Dot 的图片、结构化输出、工具和大负载已通过端到端验收。

## 验收记录

Windows 离线回归 117/117，Worker 离线回归 12/12 均通过。官方 OpenAI Python SDK 3.74.1 在回环测试中，以 Responses 和 Chat 两种格式递交真实的 JPEG 附件字节和严格 JSON Schema 请求；另以 Responses 验证客户端函数的调用、结果、拒绝、错会话、重放与通道改绑。桌面批准和 Dot 回答在这些高级测试中使用模拟数据。源代码验证没有更新在线 Worker，生产环境的高级能力和 720,000 字节上限尚未实测。

