# API 功能：原版 Codex 的可选纯文本接入

普通 `--api` 不会把 Codex 的工具声明当作“没工具”，也不会自动退回纯文本模式。**只有需要在原版 Codex 里聊天、明确不需要它运行工具时**，才在启动窗桥的 PowerShell 设置：

~~~powershell
$env:DOTWINDOW_API_CODEX_TEXT = '1'
.\.venv\Scripts\python.exe -B -m windowbridge.workspace --api
~~~

保留本机现有令牌及已验证、获准使用的通道配置。服务地址 `http://127.0.0.1:8765/v1`，模型 `dot-window`，传输为 Responses HTTP/SSE。输入发送、图片、资源保存及其他工具的许可不会因为该开关而放宽。是否需要本机人工逐轮批准仍由原审批设置决定。

**仅匹配本次实测的契约**：Windows `codex-cli 0.179.0-alpha.5.1`，`codex_exec` 客户端、完整已核对的标准工具声明、`store:false`、`stream:true`、`tool_choice:auto` 等。合成验收中，默认指令和短指令起始请求分别为 43,199 和 25,489 字节；各自的 `exec` 和按原会话完整 ID 的 `exec resume` 均显示正确答复、`turn.completed` 和退出码 0。四次均使用真实客户端和真实本机 HTTP 服务，**Dot 回答由测试夹具模拟，并非四次线上验收**。

窗桥返回 `X-DotWindow-Compatibility: codex-text-only`，保留有序的会话文字；没有原生工具、搜索、加密推理项或客户端函数。声明不会转发给 Dot，返回的 `tools` 为空，即使模型输出像调用的 JSON 也只是文字。版本/声明改变、必选函数、提交工具结果或不支持的控制项都会失败，不会静默放宽检查。切回默认严格入口：退出当前实例、清除或将上述变量设为 `0`，再正常启动。默认模式对本次两个 Codex 样例都返回 `400 unsupported_parameter (reasoning)`，并未发送给 Dot。

可复测：用项目虚拟环境运行 `scripts/native_codex_probe.py --codex <实际安装的codex.exe完整路径>`，再加 `--opt-in` 重跑。两者仅使用临时空配置、本机随机端口、合成回执，且不复用你的项目或既有 Codex 会话。想调用允许的客户端函数，应使用标准 SDK 的函数模式；不要把这个纯文本开关当成可执行 shell 或 MCP 的 Codex 代理。

