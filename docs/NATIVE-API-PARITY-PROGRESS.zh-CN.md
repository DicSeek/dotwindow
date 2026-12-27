# DotWindow OpenAI 原生 API 对齐进度（阶段 1 / 2 / 3）

> 本文档严格区分 **L0/L1 本地离线验证** 与 **L2 真实 Dot 通道实测 / 线上 Worker 部署**。所有默认严格模式开关均保持关闭（`0`/`False`），不改变既有安全与兼容性边界。

## 一、已完成能力总览

### 阶段 1：HTTP/协议、参数兼容、工具与多模态基础对齐
- **HTTP/1.1 网关与统一 SSE**（[http.py](../windowbridge/api/http.py)、[response_events.py](../windowbridge/api/response_events.py)）：
  - `Handler.protocol_version = "HTTP/1.1"`，JSON/二进制响应附带 `Content-Length`，SSE 流显式关闭连接。
  - 有界 `Transfer-Encoding: chunked` 解码，按 RFC 9112 拒绝同时携带 `Content-Length` + `Transfer-Encoding` 的请求走私、拒绝未知编码、超限返回 `413`。
  - 允许 `Host` 为 `127.0.0.1:<port>`、`localhost:<port>`、`[::1]:<port>`，继续拒绝 `Origin` 与非回环主机。
  - 统一 Responses SSE 输出 `response.in_progress` 及混合输出（`message` + `function_call` / `custom_tool_call`）。
- **参数兼容与多模型路由**（[capabilities.py](../windowbridge/api/capabilities.py)、[profiles.py](../windowbridge/api/profiles.py)、[http.py](../windowbridge/api/http.py)）：
  - 新增 `NativeControls` 与 `parse_native_controls(...)`。
  - 开启兼容开关后，对采样/预算类无法强约束参数（`temperature`/`top_p`/`frequency_penalty`/`presence_penalty`/`seed`/`max_output_tokens`/`max_completion_tokens`/`max_tokens`/`prompt_cache_retention`/`service_tier`/`truncation`）校验范围并通过 `X-DotWindow-Ignored-Parameters` 透明披露，绝不静默伪造约束。
  - 支持本地可执行/提示控制：Chat `stop` 序列截断、`text.verbosity`/`verbosity`、`user`/`safety_identifier` 元数据、以及多子模型（`children.MODELS` 除 `AUTO` 外）及其合法 `reasoning.effort` / `reasoning_effort` 校验与路由。
- **工具与 Agent 引擎升级**（[tools.py](../windowbridge/api/tools.py)、[tool_catalog.py](../windowbridge/api/tool_catalog.py)、[agent_turn.py](../windowbridge/api/agent_turn.py)）：
  - `allow_declared`：可选放宽至最多 64 个客户端自声明普通 `function` 工具（DotWindow 从不本地执行工具，仅返回提案并保持严格 Schema / HMAC `call_id` 校验）。
  - 扩展 `_LooseSchema` 支持 `anyOf`/`oneOf`/`allOf`/`const`/`default`/`exclusiveMinimum`/`exclusiveMaximum`/`pattern`（含 ReDoS 校验）/`format` 及递归字典 `additionalProperties`，继续拒绝 `encrypted: true`（`unsupported_protected_tool_schema`）。
  - 支持 `dotwindow.function.proposal.v2` 与 `dotwindow.agent.proposal.v3` 可选 `message` 字段实现 `message` + tool call 混合输出；支持显式开启单代码块围栏 JSON 解析（严格默认仍关闭）。
  - `prepare_agent(..., allowed_models=...)` 支持多子模型，`DesktopContinuations` 支持纯文本多轮增量续接（分叉/附图/契约变更严格失效）。
- **多模态与资源分页/压缩**（[responses_images.py](../windowbridge/responses_images.py)、[files.py](../windowbridge/api/files.py)、[pdf.py](../windowbridge/api/pdf.py)、[resources.py](../windowbridge/api/resources.py)）：
  - 新增静态 WebP/GIF 解码归一化（严格拒绝动图 GIF/WebP）；可选跨历史用户消息附图（最多 3 张）与 `detail` 提示（`auto`/`low`/`high`/`original`）。
  - Files 上传支持 `expires_after[anchor]` 与 `expires_after[seconds]`，并支持 Chat `image_url.file_id` / `file.file_id` 解析。
  - PDF 支持可选内联 `data:application/pdf;base64,...`（仍经有界沙箱提取）与 Chat `file` 部件。
  - 资源分页新增 `before` 游标（与 `after` 互斥），支持 `include` 校验（仍拒绝 `reasoning.encrypted_content`）；新增可选本地明文摘要 `POST /v1/responses/compact`（响应头 `X-DotWindow-Compaction: local-plaintext-summary`，拒绝伪造官方加密 compaction 与未完成工具调用）。

### 阶段 2：渐进分片传输、多通道弹性调度与预检工具
- **Worker 与客户端渐进分片**（[index.js](../site/worker/index.js)、[conversations.py](../windowbridge/conversations.py)、[capacity.py](../windowbridge/api/capacity.py)、[workspace_controller.py](../windowbridge/api/workspace_controller.py)）：
  - `stage === "taken"` 时即可按严格身份/代际/`mid`/字节边界读取已提交的 `bridge_reply_part` 分片（`replyPartial: true`）。
  - `NativeController(..., progressive_parts=True)` 仅对纯文本直连请求启用 `call.on_text_delta` 实时推送（工具提案、JSON Schema、`json_object`、`stop` 序列与子助手封装仍保持全量校验后原子释放）；完成后校验 `answer` 前缀一致性，不匹配 fail-closed 返回 502。
  - 诚实边界：`upstream_token_streaming` 仍为 `"unavailable"`，分片属于粗粒度渐进片段，而非 token 级原生流式。
- **多通道健康度与冷却退避**（[scheduler.py](../windowbridge/api/scheduler.py)）：
  - 通过 `lane_diagnostics()` / `lane_health()` 追踪最近窗口内的完成、失败、取消、超时与连续失手次数。
  - 连续失手达到阈值后对异常通道降权并进入有界指数冷却（60s–300s），多通道同时可用时优先健康通道，单通道或全冷却时不会死锁；新 generation 绑定自动清零。
- **预检与 L2 验收脚手架**（[phase2_preflight.py](../scripts/phase2_preflight.py)、[native_l2_runner.py](../scripts/native_l2_runner.py)）：
  - `python -m scripts.phase2_preflight --json`：离线检查 `site.mjs`、`site/scripts/build.mjs`、Worker 必备能力标记与 `DotWindow-A项目授权.txt`。
  - `python -m scripts.native_l2_runner --dry-run`：100% 离线覆盖 6 组验收场景（256 KiB 分片、渐进分片、文本/工具续接、A+B 并发与冷却回退、JSON+图片+工具混合、HTTP/1.1 chunked+`localhost`+`input_tokens`+`compact`），报告自动脱敏并标注 `L0_L1_DRY_RUN`。

### 阶段 3：Token 估算、WebSocket、非聊天扩展与可选官方全量直通
- **离线 Token 估算**（[usage_estimate.py](../windowbridge/api/usage_estimate.py)）：
  - 优先使用本地已缓存 `tiktoken`（绝不联网），否则使用确定性有界 UTF-8/CJK/ASCII 估算器。
  - 支持 `POST /v1/responses/input_tokens`、响应 `usage`（通过 OpenAPI `ResponseUsage` / `CompletionUsage` 契约）以及 Chat `stream_options.include_usage: true`，全部强制附带 `X-DotWindow-Usage: estimated`。
- **Responses WebSocket Mode**（[ws.py](../windowbridge/api/ws.py)）：
  - 纯 Python 标准库实现 RFC 6455 握手（`101` / `Sec-WebSocket-Accept`）、掩码校验、分片重组、`ping`/`pong`/`close` 及字节上限。
  - 支持 `GET /v1/responses` 升级、多轮 `response.create`（嵌套与扁平格式）、`response.cancel` 与错误帧（不中断连接）。
- **本地扩展端点与仅回环适配器**（[extensions.py](../windowbridge/api/extensions.py)）：
  - DPAPI + 按 principal 隔离的 `/v1/uploads*`（分块上传+MD5 校验入库 `Files`）、`/v1/batches*`（异步 JSONL 批处理调用本地 `pending`）、`/v1/vector_stores*`（确定性 BM25 词法检索，头 `X-DotWindow-Search: local-lexical`）。
  - 可插拔仅回环适配器 `/v1/embeddings`、`/v1/audio/*`、`/v1/moderations`（严格校验仅允许 `127.0.0.1`/`localhost`/`[::1]`，拒绝非回环与 redirects，杜绝 SSRF）；无外部地址时 `/v1/moderations` 可选本地规则检查（`X-DotWindow-Moderation: local-rules`），其余返回诚实 `501 adapter_not_configured`。
- **可选官方全量直通**（[official.py](../windowbridge/api/official.py)、[official_gateway.py](../windowbridge/api/official_gateway.py)）：
  - 默认严格模式不变；显式 `DOTWINDOW_API_OFFICIAL=1` + `DOTWINDOW_OFFICIAL_FULL=1` 且使用独立 `DOTWINDOW_OFFICIAL_LOCAL_TOKEN` 时直通官方 `/v1` 端点（绝不静默回退到 Dot，绝不跟随重定向，脱敏本地令牌）。

## 二、启动环境变量开关（全部默认 `0`）

| 环境变量 | 默认值 | 作用 |
|---|---|---|
| `DOTWINDOW_API_FULL_PARITY` | `0` | 一键开启本地安全对齐包（等效启用下方标注 ★ 的开关，**不会**开启付费官方路由或外部适配器 URL） |
| `DOTWINDOW_API_COMPAT_HINTS` ★ | `0` | 启用采样/预算兼容参数校验披露、Chat `stop`、`verbosity`、围栏 JSON 工具提案容错 |
| `DOTWINDOW_API_ALLOW_DECLARED_FUNCTIONS` ★ | `0` | 允许最多 64 个客户端自声明普通 `function` 工具 |
| `DOTWINDOW_API_ESTIMATE_USAGE` ★ | `0` | 启用 `POST /v1/responses/input_tokens`、估算 `usage` 与 Chat `include_usage` |
| `DOTWINDOW_API_LOCAL_COMPACT` ★ | `0` | 启用 `POST /v1/responses/compact`（本地明文摘要） |
| `DOTWINDOW_API_CHILD_MODELS` ★ | `0` | `1` 暴露全部已验证 Dot 子模型，或传逗号分隔列表 |
| `DOTWINDOW_API_HISTORY_MEDIA` ★ | `0` | 启用历史用户消息 `file_id`/图片、`detail` 提示、内联 PDF 与 Chat 媒体部件 |
| `DOTWINDOW_API_WEBSOCKET` ★ | `0` | 启用 `GET /v1/responses` RFC 6455 WebSocket 模式 |
| `DOTWINDOW_API_EXTENSIONS` ★ | `0` | 启用 `/v1/uploads*`、`/v1/batches*`、`/v1/vector_stores*` |
| `DOTWINDOW_API_PROGRESSIVE_PARTS` | `0` | 启用纯文本 `taken` 阶段渐进分片 SSE/WS 推流（需 Worker 同步支持） |
| `DOTWINDOW_API_LOCAL_MODERATION` | `0` | 在未配置 `MODERATIONS_URL` 时启用本地规则审查（`local-rules`） |
| `DOTWINDOW_API_EMBEDDINGS_URL` / `AUDIO_URL` / `MODERATIONS_URL` | 未设置 | 仅允许回环地址的本地推理服务适配器 |
| `DOTWINDOW_OFFICIAL_FULL` | `0` | 需配合 `DOTWINDOW_API_OFFICIAL=1` 与独立令牌，启用官方 `/v1` 全量直通 |

## 三、验证证据与诚实边界（L0/L1 vs L2 与上游限制）

- **已验证（L0/L1，全部在离线 / `offscreen` 环境执行）**：
  - 全量单元测试（默认 `.venv`）：`unittest discover -s tests` → **407/407 执行通过（0 失败，0 错误，11 跳过）**。
  - **补跑全部 11 项跳过测试（隔离临时 venv + 本地 wheel，未改动 `.venv`）**：通过 `PYTHONPATH` 注入独立临时环境中的 `openai==3.74.1`、`openai-agents==0.28.0`、`jsonschema==4.25.1`，并指定 `releases/Native-API-local-20261221/pdf-runtime/` 下的本地 `pypdf-7.4.2-py3-none-any.whl` 与 `pypdfium2-5.15.2-py3-none-win_amd64.whl`：
    - `test_codex_parity_events`、`test_native_contract`、`test_native_resources`、`test_native_scheduler_sdk_retry`、`test_native_tools_sdk`、`test_native_pdf` → **33/33 通过（0 跳过，0 失败，0 错误）**。
    - `scripts.native_s01_offline` → **通过（退出码 `0`，3 次独立实例重启、双凭据隔离、4 族资源通过）**。
    - `scripts.native_b01_offline` → **通过（退出码 `0`，派发前取消 0 次发送、`starting_after=1` 游标续传一致）**。
  - 真实 OpenAPI 3.1.0 Schema 校验（`jsonschema.Draft202012Validator` + `tests/contract/m0-openapi.json.gz`）：覆盖 `Response`、`ResponseStreamEvent`（含 `response.in_progress`、混合 `message` + `function_call`、渐进 SSE 与 WebSocket 多轮事件）、`CreateChatCompletionResponse`（含子模型、混合输出、`file_id` 历史图）及 `CreateChatCompletionStreamResponse`（含 `choices: []` 用量块）。
  - `node tests/site.mjs`：**17/17 通过**。
  - `python -m scripts.phase2_preflight --json`：**`ok: true`**（`live_deployment_performed: false`）。
  - `python -m scripts.native_l2_runner --dry-run`：**6/6 通过**（`L0_L1_DRY_RUN`，`live_dot_verified=False`）。
  - `.\DotWindow.cmd --self-test`：`DotWindow 1.3.2 offline UI OK`（退出码 `0`）。
  - `http.parity_options_from_env(env)` 已从 [workspace.py](../windowbridge/workspace.py) 提取并完成单测；`_handle_responses_websocket()` 已加固输出形态校验、`_WsTurnHeaders` 隔离 `Idempotency-Key` 与 `store`/`metadata` 同步。
  - 当时已将渐进分片补丁同步到私人站点源码，保留原站点身份和六个数据库迁移文件。构建生成的 Worker 与源码逐字节一致。
- **尚未执行 / 受外部环境阻塞（L2 / 线上发布）**：
  - 此次验证只覆盖本地构建。线上能力需在原站点完成发布后单独检查，参见[升级说明](SETUP.md)。
  - 本机当前存在无 `--api` 参数运行的 `windowbridge.workspace` GUI 进程（PID `1968`），端口 `8765` 未监听；为避免中断用户现有会话或未经确认联系真实 Dot，本次**未强杀原进程、未自启 `--api`、未执行真实 A/B 通道 L2 验收**。
- **上游平台硬边界（无法靠本地代理伪造）**：
  - Dot 上游本身不提供原生 token 级流式输出（仅支持 `bridge_reply_part` 粗粒度渐进分片）。
  - Dot 上游不提供权威计费 `usage`、`logprobs`、官方加密 `compaction` 或 `reasoning.encrypted_content`。
  - 真正的神经向量检索、语音合成/转写、多模态审查需挂载本地回环模型服务或显式使用官方直通路由。

## 四、Worker 部署与 L2 真实通道验收步骤

1. **运行离线预检**：
   ```powershell
   .\.venv\Scripts\python.exe -B -m scripts.phase2_preflight --json
   .\.venv\Scripts\python.exe -B -m scripts.native_l2_runner --dry-run
   ```
2. **部署 Worker**（由操作员在受控窗口执行）：确认预检中 `apiTextVersion`、`replyPartsVersion`、`replyPartial`、`cancelVersion`、`pairVersion` 全绿后，发布构建后的 `site/worker/index.js` 至绑定站点。
3. **通道 A/B 授权与连通性**：按 `DotWindow-A项目授权.txt` 完成通道 A 工具授权，并执行通道 B 接单验证（避免通道 B 长时间未接单进入冷却）。
4. **执行 L2 真实通道验收**：在本地测试端口确认服务运行后，显式传入 `--live --base-url http://127.0.0.1:<port>/v1 --confirm-live` 运行 `python -m scripts.native_l2_runner` 并留存脱敏报告。
