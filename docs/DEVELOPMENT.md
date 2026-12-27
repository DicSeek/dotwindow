# 构建与测试

[首页](../README.md) · [私人部署](SETUP.md)

## 源码结构

| 组件 | 职责 |
| --- | --- |
| `windowbridge/workspace.py`、`channel_pool.py` | PySide6 工作区、手动确认、聊天和 API 通道选择、状态查询与退避 |
| `windowbridge/chatview.py`、`composer.py` | 对话分页、增量显示、滚动位置、Markdown 和图片预览 |
| `windowbridge/api/runtime.py`、`scheduler.py`、`workspace_controller.py` | 请求准入、持久调度、通道占用、回执核对与恢复 |
| `windowbridge/api/queue_dialog.py`、`metrics.py` | 任务队列、本机操作、耗时分位数及不含正文的续聊统计 |
| `windowbridge/api/http_request.py`、`lifecycle.py`、`streaming.py` | HTTP 消息读取、前台等待和断线处理、SSE 与 WebSocket 渐进事件 |
| `windowbridge/children.py` | 模型与等级列表、`WB_CHILD_V1` 创建及续接请求、回执校验 |
| `windowbridge/config.py`、`protect.py`、`history.py` | 本机配置、Windows DPAPI 和 SQLite 存储 |
| `windowbridge/conversations.py` | 每通道一条可复用的 HTTPS 连接，只读状态查询可在断线后重试 |
| `site/worker/index.js` | 私人站点 HTTP 入口、MCP 工具、事件订阅和暂存收发 |
| `site/drizzle/` | 建表迁移，按数字前缀顺序应用 |
| `tests/` | 使用合成数据、临时目录、模拟网络和内存数据库的测试 |

## 一次收发

Windows 确认发送后，在本机登记消息编号和所属会话。通过 `POST /channels` 将消息交给站点。站点核对当前绑定，将内容加密暂存，向对应事件订阅推送随机引用。事件重试复用事件编号，桌面端不会自动重发写请求。

Dot 通过 `bridge_take` 领取对应内容，再用 `bridge_reply` 交回结果。桌面端读到完整结果后先保存，再发送已读确认。状态通常依次经过 `sending → received → taken → answered`。轮询可能跳过中间状态。B 若使用 `bridge_check_b`，领取时会换发引用。

每条子助手请求的第一行为 `WB_CHILD_V1`。后续包含处理规则、回执示例以及一行 JSON 数据。A 负责调用原生工具并返回 `mid`、`alias`、`ok`、`handle`、`model`、`reasoning_effort` 和 `reply`。失败时保留 `mid`、`alias` 并返回 `ok=false` 和 `error`。引用在同一绑定代次中不能由其他会话复用。

## 本地复验

使用带有 Python 3.13 的 Windows 环境。站点测试另需支持 `node:sqlite` 的 Node.js 24 或 26。先按[首页](../README.md)创建虚拟环境，再在仓库根目录运行下列命令。

```powershell
.\DotWindow.cmd --version
.\DotWindow.cmd --self-test
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node tests/site.mjs
.\.venv\Scripts\python.exe -B scripts/release.py --check
```

Windows 测试覆盖聊天存储、配置隔离、回执匹配、重复确认、断线与界面状态。站点测试覆盖事件、空信号、消息收发、撤销、B 独立领取和订阅续期等路径。GitHub Actions 运行离线测试，依赖安装需要联网。测试不访问真实账号，也不能验证真实订阅续期、模型计量或助手身份。

在完整仓库中另运行 `.\.venv\Scripts\python.exe -B scripts/build_codex_parity.py` 检查桌面预览清单。该命令只输出文件数和构建编号。公开源码包不附带预览专用构建输入。打包及独立目录验证详见[预览签收与回退](CODEX-AGENT-PARITY-ACCEPTANCE.zh-CN.md)。

可选 PDF 测试使用 `DOTWINDOW_TEST_PDF_WHEEL` 和 `DOTWINDOW_TEST_RENDER_WHEEL` 指向本机已固定的 pypdf 和 pypdfium2 文件，运行时仍校验版本和哈希。需要验收 SDK 时，另备[接口测试依赖](../tests/contract/README.md)。在干净目录复验时请分别记录通过、失败和跳过的项目数量。

## 构建 Windows x64 免安装版

使用当前 Windows 用户的 Python 3.13 x64 虚拟环境。安装 requirements.txt 中的依赖和 PyInstaller 6.22.3、pyinstaller-hooks-contrib 2026.11、Markdown 3.11.4。把已核对的 1.3.2 免安装包 notices 目录放在工作目录旁。以下命令只读其中四份固定许可证文本，校验失败会停止。

```powershell
.\.venv\Scripts\python.exe -B scripts/build_windows.py --notices ..\notices --out .\dist\windows
```

脚本只从公开清单暂存源文件，在独立目录冻结程序，生成离线指南，解压后使用临时用户目录与精简 PATH 运行界面自检。输出 ZIP 及其 SHA-256，已有同名文件时请换用空目录。可用 build-id.txt 中的后缀对应公开源码内容摘要。普通版不会随启动自动启用桌面 API。私人站点需在原部署项目中单独发布。

## 构建源码包

```powershell
.\.venv\Scripts\python.exe -B scripts/release.py
Get-FileHash .\dist\DotWindow-v1.4.0-source-MIT.zip -Algorithm SHA256
```

发布脚本依据 `scripts/release.py` 的 `PUBLIC` 清单读取文件，检查本地文档链接和版本，生成 ZIP 与对应的 `.sha256` 文件。公开包和预览包按 `.gitattributes` 统一源码换行，命令脚本用 CRLF，其余文本用 LF，图片和压缩样本保持原始字节。添加公共文件时同步更新清单。打包前还需人工核对截图和暂存内容，脚本无法识别所有敏感信息。不要分发实际部署目录、站点身份、凭据和历史记录。
