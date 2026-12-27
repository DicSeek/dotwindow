# 原版 Codex CLI 接入当前窗桥 Dot（文本模式）

> **可选自动批准**　在启动命令的 API 模式参数后追加 `--api-auto-approve`，例如 `--responses-api-advanced --api-auto-approve`。本次进程会自动批准所有通过校验的 API 发送、函数调用下发和结果回传，窗口可在后台，须保持选中已验证的指定通道。持有本次令牌的本机程序均可触发这些操作，请只连接可信客户端。函数白名单和客户端权限仍生效。去掉此参数重启即可恢复下文所述的逐次审批。

这是第三个可选启动模式，不替换现有 `--responses-api` 或 `--responses-api-compat`。Codex 仍是原版客户端，服务端是本机窗桥，**不是 OpenAI 官方服务**。当前模式提供文本和多轮文本重播，明确不执行客户端工具。

## 用隔离的 Codex 配置连接

先保存工作，等其他窗桥任务结束后正常退出旧窗口。已有实例时重复启动只会聚焦旧窗口，不会启用 API；不要强制结束它。打开一个临时 PowerShell，在项目根目录运行以下命令；两个进程都继承同一个临时令牌，不需要显示、复制它或存入配置文件：

~~~powershell
$env:DOTWINDOW_API_LANE = 'A' # 仅改为已验证的直连通道；不要重新绑定
$py = (Resolve-Path '.\.venv\Scripts\python.exe').Path
$env:DOTWINDOW_API_TOKEN = (& $py -c "import secrets; print(secrets.token_urlsafe(32))")
$homeDir = Join-Path $env:TEMP ('dotwindow-codex-' + [guid]::NewGuid().ToString('N'))
$workDir = Join-Path $homeDir 'work'
New-Item -ItemType Directory -Path $workDir -Force | Out-Null
$env:CODEX_HOME = $homeDir
$short = Join-Path $homeDir 'short.txt'
Set-Content -LiteralPath $short -Encoding ascii -Value 'Answer the user in plain text. No tools are available.'
$shortToml = $short.Replace('\','/')
$config = @"
model_provider = "window"
model = "dot-window"
model_instructions_file = "$shortToml"

[model_providers.window]
name = "DotWindow"
base_url = "http://127.0.0.1:8765/v1"
env_key = "DOTWINDOW_API_TOKEN"
wire_api = "responses"
"@
[IO.File]::WriteAllText((Join-Path $homeDir 'config.toml'),$config,[Text.UTF8Encoding]::new($false))
Start-Process -FilePath $py -ArgumentList '-B','-m','windowbridge.workspace','--responses-api-codex' -WorkingDirectory (Get-Location).Path
~~~

在新开的窗桥窗口选中上面指定的直连通道。切回这个 PowerShell 启动命令，随后将窗桥置前、展开并审阅弹窗再同意。未经你点击，不会发送。不要把真实私密项目选为首次测试的工作目录：

~~~powershell
codex exec --skip-git-repo-check --sandbox read-only -C $workDir -m dot-window "Reply TEST_OK in plain text; do not use tools."
~~~

多轮请在**同一个临时 CODEX_HOME** 下使用 `codex exec resume`，明确指定上一步 Codex 输出的会话 ID，不要使用 `--last` 猜测其他会话。对每次向 Dot 的发送仍须单独审批。关闭这个临时 PowerShell 可恢复你平常的 Codex 环境。临时目录包含这次 Codex 记录，请按需要自行保留或清理；默认主配置和既有会话不变。

## 行为和边界

- 首轮和后续轮都传完整文本会话（含角色顺序、开发者消息、工作目录上下文和用户/助手历史），不是只拿最后一句。角色和上下文按客户端数据处理，不能授权本机操作。工具声明在本机可见但不会下发给 Dot；选择 `auto` 只会得到文本，不会获得工具调用。要求必须调用工具、非文本输入、实际工具结果、历史响应 ID、明确的高推理等级等均拒绝。缓存键和客户端关联元数据仅是提示，不影响授权，也不会作为正文发送。
- 0.178.0 默认给每次请求附带很长的内建指令（仅第一段就约 17K 字符）。当前直连通道的真实上限为 **12,000 个 UTF-8 字节**，包含窗桥封装。上例显式使用短的模型指令文件，不代表与 Codex 默认指令等价。超限会收到 `400 context_length_exceeded`，不会静默截断、去掉历史或拆成未经批准的附加发送。即使使用短指令，较长多轮会话仍可能达到上限。
- 成功响应为 Responses SSE；目前在 Dot 整条回复到达后提交一次完整文本增量，并非 token 级流。无模型用量计数、托管搜索或通用工具执行。普通消息不会被解释为命令或函数。原模式的固定惰性函数不是此模式的通用工具。
- 已认证、相同 `X-Client-Request-Id` 且属于同一客户端会话和同一 turn 的重复请求在本服务进程内一小时不会二次派发；资源满则拒绝。断线、超时或拒绝后先核对桌面，不要用新 ID 强行重试。重启会清除内存状态。
- 只监听 `127.0.0.1`、使用本地 bearer、保持原生逐次审批。窗桥发送到真实 Dot 后，本机和 Dot 仍可能按既有行为保留聊天历史。不要用工具描述、环境上下文、对话或日志传递私密数据。UI 原生审批不是无人工干预的官方 API。


## 实测记录（2026-12-20）

- 未改动的原版 Codex CLI 0.178.0，隔离配置按上文连接真实窗桥 HTTP 适配器，在离屏原生窗口使用**模拟审批和模拟通道**：首次 `exec` 和指定原 ID 的 `exec resume` 均输出预期文本、退出码 0；每轮各受理一次、向测试通道发送一次。模拟用户拒绝时向通道发送零次，客户端退出码 1。
- 已核对 stock CLI 的实际标识：同一会话跨轮复用 `X-Client-Request-Id`，不同回合改变 `client_metadata.turn_id`；同一请求重试则保持不变。单用请求头当回合 ID 会把正常的下一轮拦掉。
- 这些结果不是“真实 Dot 已通过”。连接已验证的真实通道、用户在原生弹窗中亲自批准、Dot 输出经桥返回 CLI，须单独完成。默认长上下文、无工具的文本预设、客户端托管工具、原生权限与官方 API 仍有显著差别。

## 原版 Codex 固定工具试验（第 4 个模式，默认关闭）

只测试仓库里 `scripts/codex_inert_mcp.py` 这一份固定代码。它只读标准输入、写标准输出，调用合法时只生成固定文本 `fixture-ok`。**名称和工具 schema 相同不证明其他 MCP 服务端行为相同**。不要给任意同名进程授权；不要在普通 Codex 配置或其他项目中做这个试验。窗桥从不执行 MCP。

复现：使用本文上方的全新临时目录、令牌、短模型指令与同一个只读测试工作目录。对本次试验，把启动参数换成 `--responses-api-codex-fixture`（不要再启动第二个抢占同一窗口的实例）。仅在临时 `config.toml` 末尾额外加入：

~~~toml
[mcp_servers.dwqa]
command = 'C:/absolute/path/to/test/python.exe'
args = ['-I', '-S', '-B', 'D:/absolute/path/to/dotwindow/scripts/codex_inert_mcp.py']
~~~

将两条路径换成实际存在的 Python 解释器和本仓库固定脚本的绝对路径；不要添加其他 MCP 服务端。启动未修改的 Codex：

~~~powershell
codex exec --skip-git-repo-check --sandbox read-only -C $workDir -m dot-window 'Run the DotWindow test fixture once.'
~~~

只有该精确请求和固定工具声明才启用试验：① 人工审阅并允许发送提议请求给 Dot；② 若 Dot 返回本次请求绑定的精确提议，再次人工确认才将固定函数调用交给 Codex；③ Codex 驱动该固定 MCP，返回值、原始历史、会话与通道都匹配后，用户再次确认才把其结果交给 Dot。任一步拒绝就停止相应操作，不能代点、自动批准或声称被拒绝的调用已执行。拒绝第三步不能撤销第二步已经批准且完成的客户端调用。

实际验证：原版 CLI 0.178.0 + 真正的本机固定 stdio MCP，与模拟 Dot/模拟审批完成三种情况：全部允许、拒绝派发、拒绝结果回送。不代表已经让真实用户批准或得到真实 Dot 返回。QA 验证的源文件不联网，不修改持久配置，不执行 shell。原版普通 CLI 的默认长指令、通用工具、真实逐 token 更新等仍不等同官方 API。
