# API 功能｜统一入口

本页描述现有 Windows 源码和本机测试范围。真实通道、当前版本 Codex、官方后端和站点是否已更新，以 [验收记录](NATIVE-API-ACCEPTANCE.zh-CN.md) 为准。

## 从本机源码启动

在项目的 dotwindow 目录操作。先正常退出旧的 DotWindow 进程，不覆盖配置或聊天历史。使用已有的本机 API 令牌（不要粘贴到聊天或命令历史）。当前命令示例只启用已验证的 A：

```powershell
$env:DOTWINDOW_API_LANE = 'A'
.\.venv\Scripts\python.exe -B -m windowbridge.workspace --api
```

- 服务只监听 http://127.0.0.1:8765/v1，模型别名 dot-window。客户端使用自己的模型配置，不改全局 Codex 配置。
- 同一服务提供 /v1/models、/v1/responses 和 /v1/chat/completions。请用原版客户端，不需要 X-DotWindow-Session。
- 默认仍需桌面逐次核准。明确选择 --api-auto-approve 时，本机窗桥不弹出自己的批准对话框，仅对该进程、明确配置的通道和函数生效。它不更改 Dot、客户端、远程工具、操作系统或平台独立的批准限制。右上角「… → API 任务队列…」可暂停新请求，已接收的任务继续处理。详见[队列、统计与重启恢复](NATIVE-API-SCHEDULER.zh-CN.md)。
- 仅在通道都独立绑定并已验证后，才能用 DOTWINDOW_API_LANES=A,B 代替 DOTWINDOW_API_LANE。两者不能同时设置。通道换绑后不要期待自动换路或重发。
- 配置 DOTWINDOW_API_FUNCTIONS 以逗号分隔明确允许的函数名。返回标准函数提议和参数，**由客户端决定并执行**。窗桥不会执行函数、指令、Shell 或第三方工具。工具结果按原调用 ID 对账。
- DOTWINDOW_API_STORE=1 明确启用本机保存和后台任务。SQLite 正文由 Windows 当前用户保护；本地删除不能删除上游 Dot 的聊天历史。未启用保存时需要续轮的客户端应发送完整有序历史。
- DOTWINDOW_API_FILES=1 启用本机 Files。支持 user_data、vision、单文件 4 MiB。当前 Responses 可通过己方 file_id 引用最后一条用户消息里的 PNG/JPEG（原图每张不超过 1 MiB，最多 3 张），不读取任意 URL 或路径。文件字节保存在本机，只有通过校验并选择为模型输入的附件才进入正常 Dot 派发。
- DOTWINDOW_API_REPLY_PARTS=1 只是试验开关。必须先部署支持分片的新私有站点，再单独验证绑定的 Dot 对话能按分片协议应答；旧站点和生产订阅未在此次自动更新。默认不要设置。

## 能力边界

- SSE 可以由原版 SDK 消费，但 Dot 默认整答回传，不等于逐 token 流式生成。
- 文件、通道和客户端调用权限是不同的边界。本机凭据和数据库不能使两个请求共享的上游 Dot 对话变成完全隔离。
- OpenAI 托管工具、精确模型身份与用量、采样控制、原生上下文压缩、WebSocket、真实逐段生成不能由本机协议包装产生。不要把合成测试当线上验收。
- 原来的 --responses-api-* 开关保留用于回退。切回旧版本前，先暂停接单并核对原通道在途回执，不得并开两个会消费同一通道的实例。

## 进一步核对

- [后台任务、掉线重试和取消边界](NATIVE-API-SCHEDULER.zh-CN.md)
- [可选官方路由：独立授权、费用与限制](OFFICIAL-ROUTE.zh-CN.md)
- [PDF 文字提取的离线试验和资源边界](PDF-TEXT-PROOF.md)

PDF 文字模式默认关闭。启用 Files 后，只有在 DOTWINDOW_API_PDF_WHEEL 指定版本和 SHA-256 均锁定的本机解析器时，Responses 才可从最后一条用户消息中的一个本地 PDF file_id 提取文字。限制 1 MiB、16 页；保留原文件引用，提取内容按页标明来源。不含 OCR、图像或版面理解。

已单测的 Codex 0.179.0-alpha.5.1 可单独启用 DOTWINDOW_API_CODEX_TEXT=1，兼容隔离配置的 exec 和 exec resume，仅限文字，不承诺 Codex 内置工具或完整 Agent 工作流。该模式有明确兼容响应头，不会将工具请求降级为普通成功。

- [保存、删除和会话隔离](NATIVE-API-RESOURCES.zh-CN.md)
- [Codex 纯文本联调配置和复验](CODEX-NATIVE-TEXT.md)
