# 构建与测试

[首页](../README.md) · [私人部署](SETUP.md)

## 源码结构

| 组件 | 职责 |
| --- | --- |
| `windowbridge/workspace.py` | PySide6 工作区、手动确认、状态显示和异步轮询 |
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

## 构建源码包

```powershell
.\.venv\Scripts\python.exe -B scripts/release.py
Get-FileHash .\dist\DotWindow-v1.0.0-source-MIT.zip -Algorithm SHA256
```

发布脚本依据 `scripts/release.py` 的 `PUBLIC` 清单读取文件，检查本地文档链接和版本，生成 ZIP 与对应的 `.sha256` 文件。添加公共文件时同步更新清单。打包前还需人工核对截图和暂存内容，脚本无法识别所有敏感信息。不要分发实际部署目录、站点身份、凭据和历史记录。
