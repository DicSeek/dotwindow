# DotWindow 窗桥｜OpenAI 原生 API 兼容方案书

**技术决策稿 v1.0 · 2026-12-21 复核 · 面向 Windows 动态通道版 1.3.2**

目标是让现有 OpenAI 客户端尽量只改服务地址、密钥和可用模型名，就能在窗桥上完成一次真实工作流。**保留 `--api-auto-approve`，把无需逐次批准、切换窗口不中断、工具多轮可用列为正式发布条件。** 本文为设计与验证报告，未修改运行代码，未部署站点。

## 一页决策摘要

**建议先统一接口和会话处理，再扩展通道。** 优先打通一个能被原版 SDK、Agents SDK 和 Codex 共同使用的服务。先交付文本、结构化输出、客户端函数、续轮和可恢复的后台任务。真正的逐段生成、官方托管工具、精确计量另设能力验收。

| 用户最关心的结果 | 决策 | 怎样证明 |
|---|---|---|
| 日常使用无需点同意 | 保留原开关，启动时一次选择，许可范围内全流程不弹窗 | 自动模式在后台、切页、最小化、工具续轮期间审批弹窗均为 0 |
| 接入像官方 | 一个 `/v1`、一个服务进程，同时提供 Responses 和 Chat。标准路径不强制私有请求头 | Python、Node、Agents 使用原版 SDK，不写定制 HTTP 中间件 |
| 编程助手能连续工作 | 先补完整的函数调用历史、并行结果关联、分支和重试保护 | 同一轮提出两个独立函数，结果逆序返回，下一轮继续调用，再生成最终答案 |
| 保持现有 Dot 使用方式 | 默认只走已配置的 Dot 通道，无需购买或设置额外模型 API Key | 缺失能力返回可识别错误。任何失败都不会自动转给其他服务 |
| 尽可能接近官方原生能力 | 另预留显式选择的官方后端。仅当用户另行配置并选择时，才让官方处理特定模型或端点 | 能查到请求实际走向。严禁把本地通道冒充官方模型，禁止静默付费回退 |

**最重要的实测结果**是 SDK 已经可以正常读出文字，但 Agents SDK 回放工具历史时第二轮失败。另一个能立即改善的点是响应格式。只在内存样本补齐缺失字段，当前一条 Responses 文本流就从 **3/8 个事件符合固定规范** 提升到 **8/8**。这项修复不依赖在线 Worker 更新，也不代表生成速度变快。

### 能做到哪一层

| 层次 | Dot 路线的目标 | 限制 |
|---|---|---|
| HTTP 与数据结构 | 对已声明支持的组合逐项通过官方结构校验、错误检查和 SDK 解析 | 官方接口按版本、模型、工具和账户能力变化，要固定基线 |
| 应用行为 | 在本地实现资源读写、分页、任务状态、函数回传、排队、取消和续传 | 本地保存范围、可取消阶段、上下文隔离要显式说明 |
| 模型行为 | 用确实可选的模型、真实附件、受验证的工具提议提高一致性 | 主对话的既有记忆、角色优先级、解码采样和内部推理无法由 HTTP 包装保证 |
| 平台服务 | 按需接入有对应能力的服务 | 官方托管工具、计费、精确用量、远端资源和组织管理不能由一条 Dot 对话产生 |

**决策边界**　如果要求只用 Dot 且不产生额外的官方 API 调用费用，就按前两层验收并公布第三层边界。Dot 本身的额度和计量由平台决定。如果某项业务必须使用官方的模型控制、用量或托管工具，可以直接使用官方 API，或选择本文的可选官方路由。网关的两种路由都能保留窗桥本地的无人值守设置。

### 阅读导航

- [1. 本轮实测与证据](#evidence) · [2. 当前链路与关键限制](#baseline)
- [3. 目标架构与启动方式](#arch) · [4. 无需批准与故障处理](#auto)
- [5. 端点和字段契约](#contract) · [6. 工具调用与 Agent 续轮](#tools)
- [7. 会话、保存与隔离](#state) · [8. 调度、超时与重试](#dispatch)
- [9. 流式、后台任务与取消](#stream) · [10. 模型、文件与其他服务](#capabilities)
- [11. 交付顺序与验收](#release) · [附录 A. 全字段处理表](#fields) · [附录 B. 复验方法与依据](#reproduce)

<a id="evidence"></a>
## 1. 本轮实测与证据

### 1.1 研究基线

- **项目**　以 `dotwindow/` 的实际工作目录为准。[版本文件](../windowbridge/__init__.py) 为 1.3.2，Git 基线 `f48afbd`。API 模块含未提交文件，单独检出这个提交无法复现当前状态。父目录保留旧版，本方案不对旧版做改造。
- **官方**　锁定 [OpenAI 官方 OpenAPI 仓库](https://github.com/openai/openai-openapi) 的 [openapi.json 固定版本](https://github.com/openai/openai-openapi/blob/a87fd4c77133a1d3142804403c8c277d9bfe85e4/openapi.json)。本轮下载件与该提交的 Git 文件标识一致。OpenAPI 为 3.1.0，规范内 `info.version` 为 2.3.0。以下统计排除 `?beta=true` 变体，未将所有平台管理接口混入生成接口的覆盖率。
- **环境**　Windows、Python 3.13.0、Node.js 26.13.1、`openai` Python 3.74.1、`openai` Node 7.80.0、`openai-agents` 0.28.0。测试依赖安装在独立临时目录。所有推理测试只连接本机随机端口，使用合成文本和模拟通道，关闭 SDK 自动重试，Agents 关闭追踪。
- **证据边界**　实测覆盖本地 HTTP、解析、模拟回执及部分离屏桌面逻辑。没有调用付费模型、登录真实 Dot、修改已绑定通道或更新线上 Worker。真实输出质量、在线容量、真实模型身份和生产延迟均未据此推定。

### 1.2 结果及其工程含义

| 本轮检查 | 观察结果 | 对方案的影响 |
|---|---|---|
| 项目离线回归 | Python **120/120**，其中 API **47/47**。Worker **12/12** 组通过 | 保留为迁移最低回归集，不能据此宣称官方全兼容 |
| Python 与 Node 官方 SDK，高级模式 | 两者均能列举和获取 `dot-window`，能读 Responses、Chat 非流式与流式文字，Responses 流助手能组装最终文字 | 现有 HTTP 和序列化代码可以渐进复用 |
| Python 结构化输出 | `responses.parse`、`chat.completions.parse` 均成功解析简单 Pydantic 对象 | 保留现有 Schema 校验，再测复杂对象、拒答与不完整输出 |
| 标准参数 | Responses 带 `max_output_tokens`、`background:true`、`reasoning.effort:high`、非空 `metadata` 或高级模式 `store:true` 均得到 400。Chat 带 `temperature`、`max_completion_tokens`、`stream_options.include_usage` 也得到 400 | 建立统一参数表，并区分能由网关处理和必须由模型提供的功能 |
| 工具 | 高级模式下，已列入允许名单的函数缺 `X-DotWindow-Session` 得到 400。补头，按现有专用格式回传成功。Chat 工具请求得到 400 | 标准接口应由本地凭据和调用标识关联，不要求客户端定制头 |
| Agents SDK | 单轮文字成功。声明 `echo_test` 且不加私有头时，派发 0 次。加头后第一轮成功，第二轮回放工具历史收到 400，合计只派发 1 次 | 仅移除请求头要求解决不了 Agent 循环。必须支持完整有序的历史项 |
| 内存模式 | 显式保存后用 `previous_response_id` 续轮成功，但 SDK `responses.retrieve(id)` 得到 404 | 能续轮和能检索分别验收 |
| 同时发送 | 模拟首条请求占用约 400 毫秒，第二个请求得到 `429 busy` | 先建立有界队列，再启用已验证的多通道调度 |
| 离屏桌面自动批准 | 使用真实高级模式解析、模拟站点传输和内存历史。窗口非活动，函数提议和结果回传共 2 次发送，审批弹窗 0 次，历史表新增 4 行。切到 B 后再请求 A 返回 `409 lane_unavailable` | 去除对当前页面的依赖，分离 API 保存和桌面历史 |
| Codex | [项目历史记录](SDK-API.md) 有 0.178.0 人工批准、真实 Dot 单轮文本成功记录。本机本轮仅确认安装版本为 0.179.0-alpha.5.1 | 新版本默认指令、自动批准、真实工具、多轮与重连仍待验收 |

### 1.3 一个可优先合并的格式修复

取同一条中文文本样本，调用当前序列化函数，按固定规范的 `Response`、`ResponseStreamEvent`、`CreateChatCompletionResponse` 和 `CreateChatCompletionStreamResponse` 校验。Python SDK 开启严格响应解析仍能读取该样本，所以需要同时运行独立规范校验。

| 路径 | 当前样本 | 在内存副本上做的最小修正 |
|---|---|---|
| Responses 创建态和终态对象 | 缺 `access_programs`、`temperature`、`top_p` | 规范允许未知值为 `null`，无证据时填 `null` |
| `output[].content[]` 中的 `output_text` | 缺 `logprobs` | 未请求概率时补 `[]`，创建内容、完成内容、完成项和最终对象共用同一编码器 |
| Chat 非流式 `choices[]` | 缺 `logprobs` | 未请求时补 `null` |
| Chat 流式 | 三个 JSON 数据块均通过 | 保留相应字段，另外独立验证 `[DONE]` 和事件顺序 |

修正前，Responses 与 Chat 两个非流式样本均未通过，Responses 的 8 个事件通过 3 个。修正后两个非流式对象均通过，Responses 通过 8 个，Chat 数据块仍为 3/3。**这些改动只在试验副本验证，尚未写入产品。** 空值不能用来假装支持用户显式请求的采样或概率计算。更不能据此推断其他工具、多个输出、错误和取消都已兼容。

<a id="baseline"></a>
## 2. 当前链路与关键限制

```text
客户端  →  本机 127.0.0.1:8765/v1
        →  HTTP Handler 解析为 Call，放入单槽队列
        →  Qt 定时器每 200 ms 取请求，检查当前窗口、通道和授权
        →  本机登记 mid，POST /channels 到私人站点 Worker
        →  事件通知 → Dot 通过 bridge_take 取件
        →  Dot 通过 bridge_reply 提交完整回复
        →  桌面轮询状态，保存回复，提交 ack
        →  根据同一结果生成 JSON 或 SSE，交还客户端
```

图中保存、完成 HTTP 和 `ack` 存在异步交叠。现有链路的价值是已经能按通道、代次、消息编号归属回执。最大限制是 **Dot 只交回完整的字符串**，而桌面界面同时承担请求调度、授权、记录和结果转交。

| 位置与源码 | 当前事实 | 对设计的约束 |
|---|---|---|
| [本机 HTTP 服务](../windowbridge/responses_api.py#L71) | `ThreadingHTTPServer` 有多个处理线程，但全局锁、单槽队列和高级模式额外锁让推理请求串行。`Call` 默认 90 秒 | 增加 HTTP 线程无法提高 Dot 并发。需替换全局占用和单一任务绑定 |
| [请求解析](../windowbridge/responses_api.py#L151) | 严格校验 Host、Bearer、JSON 和 Content-Length，不收浏览器 Origin、分块上传。普通体 ≤75,000 字节，高级体 ≤5,000,000 字节 | HTTP 体、编码后 Worker 载荷、模型上下文必须分段核算。浏览器直连接入单独设计 |
| [桌面发送](../windowbridge/workspace.py#L1299) | `self.current` 决定路由，`activeModalWidget()` 可暂停处理，`self.api_turn` 只有一份 | 自动批准已跳过审批框，仍可能被另一个弹窗挂起。切页不应改变目的地 |
| [SDK 解析](../windowbridge/responses_sdk.py) 与 [Codex 解析](../windowbridge/responses_codex.py#L83) | SDK 复用 Codex 文本转换。角色被放入一段文本，历史最后一项必须是 user。Codex 文本模式允许部分工具声明但不会发给 Dot 执行 | 新入口不能继续把全部请求塞入这一文本分支。要在最后一层才转换为通道可读内容 |
| [高级工具](../windowbridge/responses_advanced.py) | 最多声明 4 个严格函数，一次一个调用，结果只收 8,000 字节以内字符串。结果轮不能再次声明工具。图片和调用不能混用 | 增加长度或删除白名单不足以兼容。须支持多输出、完整历史和下一轮再次选工具 |
| [记忆](../windowbridge/responses_sdk_memory.py) 与 [工具等待记录](../windowbridge/responses_protocol.py#L257) | 文本记忆默认 300 秒、16 条、总共 196,608 字节，单快照 ≤32,000 字节。函数等待另有 300 秒、32 条的表。取用就销毁 | 目前两个机制不能统一恢复一条多工具会话。通道中间有新消息也会影响父轮匹配 |
| [历史归属](../windowbridge/workspace.py#L837) 与 [历史库](../windowbridge/history.py#L23) | 直接通道通过本地发送记录识别消息归属，正文受 DPAPI 保护 | 若单纯停止写历史，可能连回复都无法认领。必须先引入独立的 API 归属账本 |
| [Worker 输入](../site/worker/index.js#L1099) 与 [回复](../site/worker/index.js#L909) | 新能力允许输入文本 720,000 字节、合并封装 732,032 字节。旧通道文本 12,000 字节。`validText(a.reply)` 仍使用 12,000 字节默认上限 | 输出受限，长代码、工具参数和长 JSON 都可能失败。先验收大回复，再承诺长上下文应用 |
| [桌面到站点传输](../windowbridge/conversations.py) | 每通道复用连接，单次状态响应读取上限 100,000 字节，不重放写操作 | 若未来扩展大回复，不能只提高 Worker 常量。必须同步改状态读取与分片下载 |

七个旧启动模式分别覆盖基础、兼容、Codex、固定工具试验、SDK、SDK 记忆和高级功能。[启动分支](../windowbridge/workspace.py#L1655) 只能选择一种。短期保留这些入口用于回退，统一服务不在每次请求里猜客户端身份来切换权限。

<a id="arch"></a>
## 3. 目标架构与启动方式

### 3.1 三条路线的取舍

| 路线 | 优势 | 无法单独解决的事 | 结论 |
|---|---|---|---|
| 继续扩大现有高级模式 | 交付小修复快，兼容旧调用 | 会话存储和工具仍分裂，调度依赖当前窗口 | 用于第一批格式修复 |
| 统一网关，默认只用 Dot | 复用已有通道、验证、附件、历史保护和桌面体验，可本地完成大部分客户端兼容 | 无法凭空获得原生模型的全部参数与真实生成片段 | **主路线** |
| 可选官方 API 直连或独立路由 | 对原生功能最接近，有真实事件、用量与托管资源 | 需要用户另行提供合法官方凭据，数据会送至相应服务并可能产生费用 | 作为可选扩展，默认关闭，不影响主路线验收 |

### 3.2 统一服务

```text
Python / Node / Agents / Codex / 其他兼容客户端
                      │
                 /v1 HTTP 与 SSE
                      │
     身份与额度 → 请求解析 → 能力检查 → 授权决定
                      │
       Responses、Chat 各自解码，保留原始语义
                      │
   会话及任务账本 ↔ 调度器 ↔ 事件日志 → 各协议编码
                      │
        ┌─────────────┴───────────────────┐
   Dot 适配器（默认）                官方适配器（可选）
   直连 / 已验证子助手              独立授权与资源归属
        │
   已授权通道 → 私人 Worker → Dot

桌面 UI 订阅任务状态，手动模式才向 UI 请求批准。
```

**实现节奏**　第一阶段继续使用现有 Python 与 Qt，在现有处理器内部拆出纯 Python 业务逻辑，不同时替换网络栈、存储和站点。随后把 API 通道调度移至独立后台工作循环，Qt 通过线程安全的消息队列接收状态。SQLite 连接绑定各自线程，写入由单一写入器管理。支持持久后台任务和 WebSocket 时，再根据压测决定是否引入 ASGI。统一服务只能有一个通道所有者，禁止新旧进程同时消费同一条回执。

| 建议新增模块，相对 `windowbridge/` | 负责事项 | 可复用或迁移的现有代码 |
|---|---|---|
| `api/contracts.py`、`api/codecs/` | 类型、字段默认值、资源 ID、事件与错误编码 | `responses_protocol.py`、`responses_sdk.py`、`responses_schema.py` |
| `api/capabilities.py` | 模型、通道、Worker 与操作的可用组合，逐字段说明支持级别 | `children.py`、`workspace.verified`、站点状态 |
| `api/policy.py` | 返回自动允许、等待本地批准、拒绝三种决定 | `workspace.send`、`complete_api_turn` 中的审批分支 |
| `api/ledger.py`、`api/history.py` | 任务、归属、存储、续轮、工具关联、事件游标 | `responses_sdk_memory.py`、`Waiting`、`history.py`、`protect.py` |
| `api/scheduler.py`、`api/backends/dot.py` | 通道占用、派发、状态核对、取消、确认 | `conversations.py`、`apply_state`、`available`、`turn_owner` |
| `api/tools.py`、`api/media.py` | 标准函数声明与回放、Schema、图片与文件 | `responses_advanced.py`、`responses_images.py`，固定工具留在测试中 |
| `api/backends/openai.py` | 用户明确启用时调用官方服务，保留平台语义 | 新增可选依赖，不能让 Dot 桌面版强制依赖官方 Key |

### 3.3 启动与迁移

**今天即可用的命令**。在 `dotwindow/` 目录、已有本机令牌和已验证通道配置的前提下，先正常退出旧实例，再执行下列命令。高级模式要调用函数时仍需配置 `DOTWINDOW_API_FUNCTIONS`。

```powershell
.\.venv\Scripts\python.exe -B -m windowbridge.workspace --responses-api-advanced --api-auto-approve
```

**建议新增的命令，当前还不能运行**。保持现有地址和令牌变量，兼容模式配置在服务端，客户端不需要学习新的使用协议。

```powershell
.\.venv\Scripts\python.exe -B -m windowbridge.workspace --api --api-auto-approve
```

- 省略 `--api-auto-approve` 时保留逐次确认。开启后仅对该实例的 API 工作生效。由受控启动配置保留选择，普通聊天和项目窗口的权限定向保持原样。
- 保留 `DOTWINDOW_API_LANE` 单通道配置。建议另设 `DOTWINDOW_API_LANES` 指定经所有者启用的集合。两者冲突时启动失败并解释原因。不能自动占用所有私人对话。
- 旧入口维持原约定。新入口按路径和请求对象分流，允许 SDK、Codex 文本、图片、工具和会话并存。固定测试工具不进入通用服务。
- 只在启动自检、回环端口绑定和调度器就绪后显示“API 已开启”。已有实例仅被聚焦时，明确告知本次参数是否实际生效，避免误以为已经切换模式。

<a id="auto"></a>
## 4. 无需批准是服务级功能

**保留用户已经选择的体验**　只要请求通过校验并落在所配置范围内，窗桥从接收到最终回复全程无需人工点击。后台工作不依赖窗口焦点、侧栏选中项、输入框、其他对话框和桌面草稿。

| 事件 | 自动模式 | 手动模式 |
|---|---|---|
| 文本、图片或工具声明发送给 Dot | 通过校验后直接排队 | 显示完整内容并请求确认 |
| 返回一个或多个已校验的客户端函数调用 | 直接返回标准调用项，无第二次弹窗 | 展示函数名与参数，按本轮调用集合确认 |
| 客户端回传结果并继续下一轮 | 归属及结果校验后直接排队 | 按原规则确认发送 |
| 凭据无效、错通道、无权使用的工具、过期请求 | 返回明确错误，不弹窗、不转人工等待 | 在审批前拒绝 |
| 站点断开、磁盘满、通道撤销 | 任务进入明确失败或待核对状态，记录可追踪错误 | 同样保留故障状态，不把失败改写为用户拒绝 |
| 第三方客户端、远程 MCP、操作系统要求自己的批准 | 保留其独立权限流程，窗桥不代替外部系统作决定 | 同左 |

**落地要点**

1. 解析时为任务记录调用者、策略版本、候选通道、模型、允许函数、输入大小和截止时间。自动批准仅决定是否触发窗桥弹窗，客户端无法通过正文或角色改变策略。
2. 调度器选中通道后固化 `(lane, generation, mid)`。派发前和发布工具结果前重新检查通道是否有效、策略是否撤销、请求是否仍然有效。UI 切换到 B 不改变 A 的工作。
3. 现有 `QMessageBox.warning` 等错误分支在 API 请求中全部改为结构化错误。主界面只展示非阻塞状态，允许随时“暂停接收新任务”。暂停后取消未派发项或等待已接受任务排空，按按钮文案执行。
4. 默认仅绑定回环地址，使用独立本机令牌。多个客户端可分配不同凭据和工具范围。日志只保留请求编号、耗时、字节数、状态和错误码，不默认记录正文、工具实参、凭据或附件。
5. 自动批准的桌面状态与官方 `background:true` 是独立开关。前者决定是否需要人点确认，后者规定 HTTP 返回时机与异步生命周期。用户可在同步、流式和后台请求中分别使用自动批准。

**验收**　让无副作用的测试函数连续运行 100 轮，中途切页、最小化、打开设置、断开一个客户端、撤销一条测试通道。正常轮次无审批弹窗、无错投、无重复发送。撤销后受影响任务明确终止或等待核对。再重启手动模式，验证拒绝时派发为 0。[官方 MCP 文档](https://developers.openai.com/api/docs/guides/tools-connectors-mcp) 另有远程工具审批语义，必须单独实现和验收。

<a id="contract"></a>
## 5. 端点和字段契约

### 5.1 用 23 个核心操作衡量兼容进度

以 [官方固定规范](https://github.com/openai/openai-openapi/blob/a87fd4c77133a1d3142804403c8c277d9bfe85e4/openapi.json) 中的 Responses 7 个、Chat Completions 6 个、Conversations 8 个、Models 两个只读操作为分母。排除模型删除和测试版。**目前有 4 个操作至少在一个模式有实现，不能把路由存在当作操作完成。** 本地目标为 21 个操作的明示子集，另外 2 个需要可验证的计量或原生压缩能力。

| 方法与路径，均省略 `/v1` | 个数 | 当前 | 目标行为 |
|---|---:|---|---|
| `GET /models`、`GET /models/{model}` | 2 | 固定别名，详情限 SDK 系列 | 按凭据列出真实可用路由。未知或无权模型返回规范错误 |
| `POST /responses` | 1 | 部分 | 支持多项输入输出、函数、流式、会话、保存和后台 |
| `GET /responses/{id}`、`DELETE /responses/{id}` | 2 | 缺 | 按归属检索与删除。检索支持兼容的查询参数和流恢复 |
| `GET /responses/{id}/input_items` | 1 | 缺 | 返回输入项，支持 `after`、`order`、`limit` 及可用的 `include` |
| `POST /responses/{id}/cancel` | 1 | 缺 | 仅取消后台响应，取消和正常完成竞争时保留实际先到的终态 |
| `POST /responses/input_tokens`、`POST /responses/compact` | 2 | 缺 | 有真实能力才开放。字节估算和普通摘要不作为等价结果 |
| `POST /chat/completions` | 1 | 部分 | messages、工具、结构化输出、流式块、结束原因 |
| `GET /chat/completions`、`GET /chat/completions/{id}`、`POST /chat/completions/{id}`、`DELETE /chat/completions/{id}`、`GET /chat/completions/{id}/messages` | 5 | 缺 | 仅对已保存的 Chat 资源实施列表、检索、更新元数据、删除和消息分页 |
| `POST /conversations`、`GET /conversations/{id}`、`POST /conversations/{id}`、`DELETE /conversations/{id}` | 4 | 缺 | 管理持久会话。按规范区分删除会话和删除项 |
| `POST /conversations/{id}/items`、`GET /conversations/{id}/items`、`GET /conversations/{id}/items/{item_id}`、`DELETE /conversations/{id}/items/{item_id}` | 4 | 缺 | 管理有序项，验证所属会话、权限与游标 |

每个操作记录四栏结果，分别为“路由可达、对象符合规范、行为通过、真实通道通过”。对条件性支持另列模型和限制。禁止用单一百分比掩盖工具循环和流式行为的缺口。

### 5.2 统一内部对象，保留两套外部语义

客户端请求应先转换为**有类型、有顺序的项**。协议层不能在入口就将所有信息拼成一段文本。

```text
Request
  identity       本机调用者、请求追踪号、去重依据
  wire           responses | chat，原版本，显式字段和默认值来源
  route          外部模型名、执行后端、能力快照、通道约束
  context        instructions、conversation 或 previous_response_id
  items[]        message、function_call、function_call_output、其他已支持项
  tools[]        声明、执行方、Schema、选择策略、是否允许多调用
  output         输出格式、停止条件、用量要求、流式选项
  lifetime       store、background、过期时间、取消状态

Result
  id、status、created_at、completed_at、effective_parameters
  output[]       可包含多条消息和多个函数，不假设 output[0] 一定是文字
  usage?、error?、incomplete_details?、event_cursor
```

- **Responses** 储存并回放原始项顺序，区分 `input_text`、`output_text`、`refusal`、函数和结果。顶层 `instructions` 与消息角色分开。`output_text` 是 SDK 聚合便利属性，不能代替标准 `output[]`。
- **Chat** 保留 `system/developer/user/assistant/tool` 的顺序，允许带 `tool_calls` 的 assistant 内容为空，用 `tool_call_id` 对应结果。按 `choices[].index` 生成输出，准确设置 `stop`、`length`、`tool_calls` 等。未实现多候选时，仅接受 `n=1`。
- **输入适配** 区分字段缺省、显式 `null` 和用户提供的值。按操作分别处理重复键、数值范围、字段互斥和对象深度。原始消息不直接当作权限指令。对 Dot 后端，在完成模型和通道选择后才编制一次带角色和项编号的结构化文本。
- **参数处理** 每个字段有“本地实现、后端执行、明确近似、不可用”四种结果。明确近似只接受用户预先选择的兼容设置，并用响应头和任务详情披露差异。默认拒绝会改变语义但无法执行的非默认值。逐项清单见[附录 A](#fields)。
- **参数返回** 通过实际执行记录生成响应，不把客户端给出的字符串原样当成已生效设置。创建、流式终态、查询三种出口共用同一对象构造器。

**如何处理客户端自动附带的参数**

| 客户端行为 | 建议默认策略 | 用户主动选择兼容设置后 |
|---|---|---|
| 客户端始终传 `temperature:0.7`，Dot 无采样控制 | 请求发往 Dot 前指出该参数不支持 | 仅对指定客户端和指定值允许忽略，在响应头和任务详情列出忽略项。不声称该温度已生效 |
| 客户端为多轮会话传 `store:true` | 路由有存储能力时按约定保存，无能力时报错 | 不能静默改为不保存，否则下一轮会丢失状态 |
| 客户端请求 `tool_choice:required` 或强制 JSON Schema | 先核对能力，之后校验生成结果 | 不能把工具调用替换成解释性文字，也不能吞掉 Schema 校验失败 |
| 客户端只能使用固定模型名 | 优先使用客户端的自定义模型设置 | 可按凭据显式建立名称映射，在管理页和回执中公开实际后端。要求官方身份或能力保证的请求不能映射给 Dot |

每次发布把“按规范执行”和“通过用户配置放宽参数”的结果分开统计。这样既能接入选项有限的软件，也便于判断软件的哪些功能真正可用。

### 5.3 HTTP、错误和可观测性

1. 保持 `Authorization: Bearer` 本机令牌和 `127.0.0.1` 绑定。按方法、路径和查询参数分别解析，不能再对包含查询串的 `self.path` 做整串相等判断。仅支持已实现的媒体类型。文件上传另行引入有界 multipart 处理。
2. 为每次 HTTP 尝试生成 `x-request-id`，原样保留合规的 `X-Client-Request-Id` 作为关联信息。用独立的任务编号关联多次尝试。官方也将这些请求标识用于诊断，见 [API 概览](https://developers.openai.com/api/reference/overview/)。
3. 错误统一为 `error.message/type/param/code`，明确指出字段路径。区分身份错误 401、权限拒绝 403、资源不可见 404、无效参数 400、状态冲突 409、超限 413、限流 429、后端无效回执 502、暂不可用 503 和等待超时 504。此表是窗桥映射，官方具体操作的状态码优先采用固定规范与实测结果。
4. 只有可安全再尝试的临时失败才给出有依据的 `Retry-After`。若已派发且结果未知，优先提供任务状态和原请求追踪号，避免客户端把网络超时理解为未执行。不得编造官方配额或剩余令牌头。
5. 无效参数、无权工具、无法满足的模型能力在首个 SSE 字节前返回 HTTP 错误。开始流后按对应客户端协议发送失败终态，不再切换 HTTP 状态，也不发送伪成功结束块。

下面是本地能力不足时的**建议错误样例**。`unsupported_parameter` 为项目拟定的可识别代码，具体映射需用官方样本继续校准。

```json
{
  "error": {
    "message": "Model dot-window cannot enforce max_output_tokens.",
    "type": "invalid_request_error",
    "param": "max_output_tokens",
    "code": "unsupported_parameter"
  }
}
```

<a id="tools"></a>
## 6. 工具调用与 Agent 续轮

### 6.1 先打通三种客户端调用方式

| 客户端送来的内容 | 网关如何处理 | 最常见的错误 |
|---|---|---|
| Responses 保存态 | 用 `previous_response_id` 找到已保存的父响应，追加一个或多个 `function_call_output`，允许本轮重新声明工具 | 将所有父响应都当成一次固定测试工具 |
| Responses 无状态回放 | 按顺序接收原输入、历史响应中的消息和函数项、对应输出、当前工具定义。验证历史中的调用与结果 | 只允许最后一项为 user，或把同一段历史拼两次 |
| Chat 回放 | 按 `assistant.tool_calls[].id` 与 `role:tool` 的 `tool_call_id` 配对。将函数参数保留为 JSON 字符串 | 假设 assistant 一定有纯文本，或者用函数名配对同名调用 |

**取消强制的私有会话头依赖**。新接口将资源归属绑定到本机凭据与后端。已存储父轮查账本，无状态请求通过完整历史自包含。历史中的调用只作为客户端陈述的数据，不代表网关已经执行某项操作，也不授予本机权限。旧头可继续兼容，不能单独作为身份依据。一个凭据给多个程序共用时，它们属于同一权限范围，需隔离时发独立本机凭据。

### 6.2 统一工具引擎

1. **声明与策略分离**　将 Responses 的扁平函数和 Chat 的嵌套 `function` 对象转换为同一声明。区分客户端函数、原生托管工具、远程 MCP、Codex 自定义工具。先支持普通客户端函数，其他类型各自验收。自动模式下预先配置可信调用者和允许函数范围。声明某个名称不会使网关获得本机执行权。
2. **校验顺序**　解析名称、描述、Schema、`strict`、`tool_choice` 和 `parallel_tool_calls`。工具列表超出能力时明确拒绝，不裁掉尾部。按协议区分省略的 `strict` 与显式布尔值，按 [官方迁移指南](https://developers.openai.com/api/docs/guides/migrate-to-responses) 固定默认解析行为。支持不了的严格约束不降级为普通字符串。
3. **选择逻辑**　`none` 禁止生成调用，`auto` 允许纯文本或调用，`required` 需要至少一个合法调用，指定名称只能返回指定函数。`parallel_tool_calls:false` 最多一个。为真表示可返回多个函数，实际执行由客户端负责。
4. **Dot 输出**　新建版本化的内部提议格式，含本轮随机关联号及 `calls[]`。为每个提议验证本轮声明、名称、参数、数量和整体字节，再生成唯一 `item_id` 与 `call_id`。普通文字、代码块、图片中的内容或历史 JSON 不自动触发函数。只有专门的工具请求允许提议。
5. **结果回传**　按 `call_id` 配对，支持同名函数、结果逆序、工具报错以及本轮再次声明工具。允许客户端返回标准的纯文本或已支持的有类型内容列表。不支持的内容类型指出具体项。缺项、重复项或错父轮不能污染原记录。
6. **再次决策**　第一轮一旦返回函数项，本次模型调用已完成，应用层仍等待工具。结果到达后发起新一轮，可继续提出函数或结束为文字。保留原问题、参数、已完成的结果和本轮指令。不得把工具返回值拼成更高权限的开发者指令。
7. **约束与成本**　先在离线验收中达到声明 16 个小函数、同轮 2 个调用、连续 3 轮工具、单结果 32 KiB 的目标。若通道不够，在提交前失败。以后以实际可容纳的总字节和模型表现为准。这些是测试目标，不能当作当前容量。

现有 [高级工具模块](../windowbridge/responses_advanced.py#L60) 把提议规则拼在 SDK 的纯文本提示之前，后者又写明没有工具。改造时必须分别生成“纯文字”“函数提议”“结构化终答”三种一致的后端指令。JSON 结构约束应用于最终文字，工具参数使用自己的 Schema。

### 6.3 一条必须跑通的标准回归脚本

以下是**目标态** Python 代码，不需要 `X-DotWindow-Session`。假设本机预先允许无副作用的 `lookup_color`，测试后端第一轮固定返回两个不同颜色的调用。真实模型不保证一定并行，在线验收应允许合法串行计划。

```python
import os
import json
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8765/v1",
    api_key=os.environ["DOTWINDOW_API_TOKEN"],
    max_retries=0,
)
palette = {"red": "#ff0000", "blue": "#0000ff"}
tools = [{
    "type": "function", "name": "lookup_color", "strict": True,
    "parameters": {
        "type": "object",
        "properties": {"name": {"type": "string", "enum": list(palette)}},
        "required": ["name"], "additionalProperties": False
    }
}]
history = [{"role": "user", "content": "请分别查出 red 和 blue 的色值。"}]
for step in range(4):
    result = client.responses.create(
        model="dot-window", input=history, tools=tools,
        store=False, parallel_tool_calls=True
    )
    if result.status != "completed":
        raise RuntimeError(result.status)
    calls = [x for x in result.output if x.type == "function_call"]
    if step == 0:
        assert len(calls) == 2  # 仅对确定性测试后端作此断言
    if not calls:
        print(result.output_text)
        break
    history.extend(result.output)
    for call in reversed(calls):
        args = json.loads(call.arguments)
        if call.name != "lookup_color" or set(args) != {"name"}:
            raise ValueError("unexpected function")
        history.append({
            "type": "function_call_output", "call_id": call.call_id,
            "output": palette[args["name"]]
        })
else:
    raise RuntimeError("tool loop did not finish")
```

**脚本实测**　2026-12-21 从本文提取脚本，只替换回环端口，用 Python SDK 3.74.1 连接独立的本机模拟服务。第一轮返回 `call_red`、`call_blue`，第二轮输入依次包含原问题、两个调用、蓝色结果、红色结果，最后收到 `red #ff0000, blue #0000ff`。两次请求与两次响应均通过所锁定的官方结构校验，全程没有窗桥私有会话头。该试验验证了目标客户端写法。当前窗桥仍需完成 M2 才能通过同一试验。

**并行验收重点**　两个结果不能错位。同一调用不能因断线而被窗桥自动再次发布为新调用。调用方仍需对自身可能产生副作用的操作去重。客户端函数由客户端执行，窗桥没有执行任意命令的职责。参照 [官方函数调用指南](https://developers.openai.com/api/docs/guides/function-calling) 和 [Agents SDK 模型说明](https://openai.github.io/openai-agents-python/models/)。

<a id="state"></a>
## 7. 会话、保存与隔离

### 7.1 三种状态不能混为一谈

| 类型 | 应用可见的语义 | 本地实现 |
|---|---|---|
| 无状态重放 | 客户端传完整历史，`store:false` 表明不提供该响应的持久检索 | 本轮在内存中组装，终态后按策略释放内容，保留必要的短期派发标识 |
| 响应链 | `previous_response_id` 指向父响应，可从同一父节点分叉 | 不可变节点，记录本轮输入、结果和父边。上一轮的顶层 `instructions` 不自动带入下一轮 |
| Conversations | 可持续增删消息与工具项，使用 `conversation` 指定会话 | 读取有序项，串行写入。同一请求不能再传 `previous_response_id`。完成时按已承诺语义追加本轮项 |

依据 [官方会话状态](https://developers.openai.com/api/docs/guides/conversation-state)、[数据控制](https://developers.openai.com/api/docs/guides/your-data) 和固定规范。Responses 默认保存，Chat 的默认行为受项目配置影响。建议**旧启动模式保留原保存行为**。新入口在首次启用时明示本地数据策略，采用接近官方的默认值或所有者选择的不持久化设置。后者与要求永久保存的请求冲突时应在派发前返回错误。

**建议本地默认策略**　新入口 Responses 保存 30 天，到期回收。Chat 默认不保存，显式 `store:true` 才提供已保存资源。独立 Conversations 保留到主动删除或达到明示保留期。官方删除 Conversation 时不会连带删除其 items，故应单独设计“清除全部本地内容”的管理动作，并在 UI 说明可恢复范围。审批开关不改变保留策略。

### 7.2 持久化设计

建议新增独立的 `api.sqlite3`，复用 Windows 当前用户保护机制。API 正文、文件内容、工具结果、任务回放数据分开保护。以下为逻辑结构，字段可按迁移规范拆分。

| 记录 | 关键字段 | 必须保持的条件 |
|---|---|---|
| `requests` | `principal, request_id, operation, dedupe_key, body_digest, state, expires_at` | 只在具有可靠去重依据时合并请求，不以正文相同认定重复 |
| `dispatches` | `request_id, backend, lane, generation, mid, state, lease_until, ack_state` | `(lane,generation,mid)` 唯一，归属记录先于站点发送落盘 |
| `responses`、`chat_completions` | `id, principal, backend, parent_id, status, model, result_ref, expires_at` | 终态不可反向变更。用户删除或到期后不可通过列表、父链、重试缓存访问 |
| `conversations`、`items` | `owner, conversation_id, revision, position, item_id, kind, payload_ref` | 顺序和版本一致。保留项与响应之间的引用关系，避免删除一份资源误删另一份 |
| `tool_calls` | `parent_response_id, call_id, name, schema_digest, state, output_ref` | 同名不同 ID 单独处理，同一分支已接收的结果不重复消费 |
| `events`、`blobs` | `response_id, sequence_number, type, data_ref, expires_at` | 相同游标重连得到相同事件。资源删除时按引用计数和保留策略清理 |

**迁移要先改回执归属，再改历史保存**。现有 `turn_owner` 依赖桌面消息表认领直连回执。新增账本先以影子方式核对归属，确认无差异后，API 请求优先按账本匹配，再停止向普通聊天历史写入请求和附件。事务提交结果、续轮项和最后一个事件后才能向 Worker 发送 `ack`，防止站点已清除而本机还没保存。

`store:false` 也要区分三个区域。网关不提供持久响应查询，后台执行可能需要短期结果，且 Dot 自身的历史不受本地删除控制。若调用者禁止临时留存，无法满足的后台或持久会话组合应提前失败。详见[项目数据边界](../SECURITY.md)。

### 7.3 防止会话串线和重复上下文

**硬约束**　两份本地数据库记录并不能隔离同一个有记忆的 Dot 对话。传入完整历史也不能保证上游忘掉以前的内容。仅在本机分表，仍可能把会话 A 的信息带入 B。

- 调用者、后端、通道代次和对话标识共同确定路由。同一通道在租用期间绑定一个隔离范围。不同用户或必须强隔离的任务需要独立且验证过的上游上下文。无法提供时拒绝强隔离请求。默认继续定位个人使用。
- 对**有独立上游上下文**的连续对话，选择增量输入或完整历史回放其一。只有确认上游上下文仍然有效且父节点恰好匹配时，才发送增量。分支须从可信的父快照开始，另开上下文。没有新上下文就明确返回能力不足，不能往同一已前进的对话追加旧分支。
- 对**共享且保有历史的直连 Dot**，明确标注“主对话记忆可能影响结果”。不对外承诺无状态推理或严格角色边界。单纯加“请忘记”提示不能通过隔离验收。
- 用合成标记做 A/B 验收。验证路由层 B 的载荷不含 A 的标记，再检查模型回答是否泄露。至少覆盖重启、重绑、不同凭据和兄弟分支。抽测成功不能充当上游强隔离证明。

<a id="dispatch"></a>
## 8. 调度、超时与重试

### 8.1 从单通道串行到有界并发

1. 用按请求索引的任务表替换单一 `api_turn`。移除全局占用前，先把普通聊天、项目窗口、子助手和 API 的通道占用整合到同一份仲裁逻辑。一个通道同时至多有一轮站点任务。
2. 新会话先筛选已授权、完成验证、没有待确认回执、容量足够且满足上下文隔离要求的通道，再按排队长度、最近耗时和公平性调度。既有会话固定原路由。上游断开不能自动改绑、重发或换模型。
3. 初始参数建议限定等待队列 32 条、每凭据最多 8 条，另设总字节和图片解码预算。按凭据轮询，避免大请求独占。队列满返回 429。单一通道只获得排队能力，两个真正独立且空闲的通道才允许两个并行派发。
4. 继续使用 [Worker 的条件写入](../site/worker/index.js#L1146) 处理并发竞争。`answered` 但尚未 `seen` 时，快速工具回传在本地等待对应父轮确认，不能夺取通道。原回执必须由正确所有者处理。
5. 将排队时间、连接时间、等待 Dot、桌面轮询、回传和客户端断线分别计量。现有 90 秒 HTTP 等待与 Worker 未领取 15 分钟、已领取 60 分钟的释放条件是不同的时钟。不能用 HTTP 超时直接认定远端任务已经结束。

### 8.2 发送状态机与断线恢复

```text
validated → queued → reserved → dispatch_intent → sent → taken
                                      │                   │
                                      └→ uncertain         └→ answered
                                           │                      │
                                       只核对原编号        本地提交结果与事件
                                           │                      │
                                       确认实际状态          ack → 释放通道
```

上图是内部进度，客户端只见所请求协议定义的状态。`uncertain` 不作为自创的官方响应状态输出。

| 故障时间点 | 处理 | 验收断言 |
|---|---|---|
| 排队中断线 | 同步请求撤下，已接受的后台任务继续 | 未提交同步请求的上游发送次数为 0 |
| 记录意图后写请求超时 | 按原代次和 `mid` 查询 Worker，禁止当作新任务再次发送 | 即使进程重启也不出现第二次自动发送 |
| 已取件后用户取消 | 使用匹配的取消能力核对最终状态，记录是否只停止本地等待 | 历史中的迟到回答不能写入任何后续请求 |
| 回答已保存，`ack` 丢失 | 只重试相同回执的确认，避免重复写入和重新生成 | 原结果可取，确认不会作用于新消息 |
| 结果已交给客户端但连接中断 | 对有保存权的请求重取原对象或恢复事件。无保存权时返回可说明的状态 | 不能悄悄启动第二次工具调用 |
| 查询发现代次已变化 | 终止旧绑定的路由，保留可追踪的故障记录 | 不读取新代次内容来完成旧请求 |

### 8.3 官方 SDK 会自行重试

[Python SDK](https://github.com/openai/openai-python#retries) 和 [Node SDK](https://github.com/openai/openai-node#retries) 对部分网络错误、408、409、429 和 5xx 有自动重试行为。Codex 还有独立的请求与流重试设置。当前实现对部分请求标识做一小时进程内去重，但重启会丢失，且 `X-Client-Request-Id` 主要用于追踪。

**建议的去重规则**

- 通用客户端允许显式提供本地幂等键，标准客户端无需添加该键才能正常使用。组合调用者、操作、逻辑请求键与规范化请求摘要。相同键、相同输入复用在途任务或可恢复结果。相同键、不同输入明确报冲突。
- 对经过版本验证的 Codex 请求，可用 `session_id + turn_id + 本轮输入项序号或调用集合 + 输入摘要` 辅助识别重试。同一 turn 后续正当的工具往返不能被当作重复。不要仅凭会话 ID 或单一请求头去重。
- 没有可靠标识时，不能同时保证“网络重试只执行一次”和“用户重复提交相同问题能正常执行”。对此只承诺网关不主动重派不明状态的任务，客户端需配合提供稳定标识。优先用 `max_retries=0` 做故障定位，再用 SDK 默认值做发布验收。
- 工具结果先校验、再预留、最后和新一轮派发一起提交。派发前确定失败可释放预留。派发状态未知时保持锁定直至核对，不能先删除唯一续轮凭证。客户端已经执行的外部操作不因网关取消而回滚。

<a id="stream"></a>
## 9. 流式、后台任务与取消

### 9.1 先修好事件，再研究首字速度

[官方流式指南](https://developers.openai.com/api/docs/guides/streaming-responses) 区分 Responses 的语义事件与 Chat 的增量数据块。建议两套编码器共享一条内部事件记录，不能把同一套帧只改字段名就发给两个接口。

| 模式 | 事件要求 | 不得混淆的指标 |
|---|---|---|
| Responses 文本 | `response.created`，适用时 `response.queued`、`response.in_progress`，依次发送项和内容的 added、文本 delta、done，最后完成项和响应 | HTTP 头、首个事件、首个非空文本是三个不同的时间 |
| Responses 函数 | 独立 `output_index` 和 `item_id`，准确生成 `response.function_call_arguments.delta/done`，完成项包含完整参数 | 参数是 JSON 字符串。片段不能触发部分执行 |
| Chat | `chat.completion.chunk`，角色、正文或 `delta.tool_calls[index]`、结束原因。支持并请求真实用量时，最后附 `choices:[]` 的统计块，然后 `data: [DONE]` | 普通文字 `stop` 与工具 `tool_calls` 不混用 |
| 失败或未完成 | 对应 Responses 生成 `response.failed` 或 `response.incomplete`，传出有据可查的原因。Chat 使用相应错误或结束原因 | 服务器异常、拒答、内容截断和客户端断线不能都当作成功 |

**事件不变量**　同一响应内 `sequence_number` 单调增长，标识不变。按索引拼接增量应与最终项完全一致。每个开始的项只有一个结束归宿，响应不能重复成功。网络中断不能补造完成事件。心跳只保活，不计作首字，重连也不重复上游生成。

### 9.2 三个层次的 Worker 方案

**第一层，立即实施。** 现有 `bridge_reply` 只有完整回答。保留“整答后一次增量”，让客户端能消费正确的 SSE。等待期间按兼容性测试结果发送 SSE 注释保活。将服务状态标为“整答回传”，禁止等到全文后切成字符并延时发送来冒充真实增量。

**第二层，解决长回复。** 在离线 Worker 实验中增加版本协商和独立分片信道，建议能力标识为 `replyPartsVersion`、`maxPartBytes`、`maxReplyBytes`。旧客户端和旧 Worker 继续走 12,000 字节路径。新协议需同时修改桌面、站点表和 Dot 可使用的回传工具。

1. 每片绑定当前所有者、通道、代次、消息、序号和结束标志。相同序号相同内容可重复确认，冲突内容拒绝。限制片数、累计字节与保留时间。
2. Worker 提供按游标读取的有界结果页。状态轮询只返回进度与可读范围，避免突破桌面 100,000 字节读取限制。逐页校验 UTF-8 边界与最终完整性，确认保存后再统一回收。
3. 连续正文可以在确实收到新片时转成增量。严格 JSON 和工具参数在通过完整校验前不发布为可用调用。断片、乱序、取消、迟到和重启都要有测试。
4. 先让离线生产者分片，再以真实 Dot 验证能否在一轮内多次提交、能否稳定保持顺序。若上游只能在生成完毕后分片，这只解决长度问题。若连多次提交都不可靠，保留整答路径，禁止自动追加多轮“继续”来伪造一轮。

**第三层，真实增量。** 只有上游在答案尚未完成时确实产生可转发的新内容，才开放真实增量标识。记录上游首片、桌面首片、客户端首个非空文本和最终完成时间。连续向工具主动分段回报属于分段进度，不能宣传为原生逐 token 推送。若没有受支持的增量来源，保持第二层边界，或由用户明确选择支持原生流式的后端。

### 9.3 异步资源

- `background:true` 首先持久登记任务，快速返回有 ID 的有效 Response。`GET /responses/{id}` 查询状态及结果。保存期、临时执行数据和清理时间在服务配置中可见。当前官方文档指出即使 `store:false` 也会有后台执行临时数据，见 [Background mode](https://developers.openai.com/api/docs/guides/background)。
- 仅对创建时支持流式恢复的任务实现 `GET /responses/{id}?stream=true&starting_after=N`，回放严格大于 N 的事件并与在途事件无缝衔接。若游标过期，返回明确错误，不重跑原任务。
- `POST /responses/{id}/cancel` 只用于后台响应。未派发直接撤销，已派发调用 Worker 支持的匹配取消操作。已完成的结果优先返回真实终态。站点丢弃后续回执不代表远端计算或客户端已经执行的工具被撤销。
- 自动批准不代表能在关闭进程后继续运行。第一版要求窗桥服务进程存活，关闭 UI 可以选择驻留。彻底退出后重启，按账本恢复查询和可恢复任务，未确认的写入禁止自动重派。
- [Responses WebSocket](https://developers.openai.com/api/docs/guides/websocket-mode) 排在 HTTP/SSE 后。需要独立测试连接级续轮、缓存未命中、断开与跨资源隔离。当前不要把 `supports_websockets` 标为真。Realtime 音视频另有协议，不能以开通 WebSocket 替代。

<a id="capabilities"></a>
## 10. 模型、文件与其他服务

### 10.1 模型列表与推理等级

[子助手配置](../windowbridge/children.py) 含模型及推理等级候选，源码注明可用性随账户变化。直连 API 走主通道的 `send`，没有自动调用子助手模型选择流程。不能把静态列表照搬到 `/models` 作为可用承诺。

| 建议标识 | 路由 | 准入条件 |
|---|---|---|
| `dot-window` | 当前直接通道 | 有效绑定、通过验证，展示其真实输入输出能力 |
| `dot-child-<alias>` | 单独创建并固定引用的子助手 | 所选模型和等级能成功创建、续轮、核对回执。明确显示“来自上游回执，非独立证明” |
| 官方实际模型 ID | 用户预先启用的官方路由 | 只有官方服务真实可用时才按该身份提供，独立设置数据范围与费用限制 |

**模型目录来源**　取本机配置允许范围、后端声明、当前站点能力、最近一次验证的交集。模型暂时忙只影响调度，撤销或代次变化要使旧能力失效。标准 `/models` 保持官方对象结构。详细上限、真实流式、支持的工具和验证时间放在本机管理界面，或可选的 `/dotwindow/v1/capabilities`，不强制标准客户端探测。

`reasoning.effort` 和 `reasoning_effort` 只能映射到确实能控制的等级。新建子助手时选择并验证，续轮中发生冲突应明确要求新建会话。不能把“请多思考”当作已设置推理预算。不可获取的内部推理、加密项、概率、缓存命中和计费均不伪造。

### 10.2 多模态、Schema 和计量

| 功能 | 当前基础 | 下一步与边界 |
|---|---|---|
| 图片 | [现有图片解析](../windowbridge/responses_images.py) 只接收最后一条用户消息里的内嵌 PNG/JPEG，最多 3 张，每张原始 ≤1 MiB，自动细节，统一编码 | 支持已归属的 `file_id`、多轮附件引用和文字顺序。每次计算编码后总字节。后端不能实现高细节时拒绝该要求 |
| 文件 | 没有标准 Files 资源 | 独立实现上传、列表、元数据、下载、删除 5 个操作。使用有界分块和按凭据隔离的存储。默认不从客户端提供的本机路径或任意网络 URL 自动取件 |
| PDF | 没有原生输入路径 | 本地提取文字与逐页图像，保留页码。如只能处理文字，明确标成文字提取模式，不能承诺图表理解。[官方文件输入](https://developers.openai.com/api/docs/guides/file-inputs) 说明 PDF 还涉及页面图像 |
| 结构化输出 | [Schema 校验器](../windowbridge/responses_schema.py) 已有闭合对象和有界检查 | 保留“提示生成后校验”的可验证结果，测试嵌套、可空、枚举、引用、拒答和截断。默认不额外发起修复轮次。它无法提供原生约束解码保证。[官方结构化输出](https://developers.openai.com/api/docs/guides/structured-outputs) |
| 计量 | Responses 当前 `usage:null` | 显示真实传输字节，可选估算另列出处。只有已知分词与消息转换且计数经过核对，才提供对应输入计数。隐藏推理、缓存与实际消耗只能来自真实后端。[官方 Token 计数](https://developers.openai.com/api/docs/guides/token-counting) |

### 10.3 超出聊天生成的能力

| 类别 | 建议处理 |
|---|---|
| Web Search、File Search、代码解释器、远程 MCP | 单独建设有授权的工具适配器，保留调用项、来源引用、结果、权限及错误。若无对应服务，明确不可用。普通客户端函数不标成官方托管工具 |
| Embeddings、向量库 | 只有固定的嵌入模型、维度及版本标识可用时开放。索引与查询必须同一向量空间，换模型需重建索引 |
| Images、Audio、Realtime、视频 | 各自需要生成或实时媒体后端。先对每个服务分别做最小端到端测试，不能用文字说明代替媒体返回 |
| Batch、上传分片、Webhooks | 建立异步任务和文件资源后再实现。私人站点已有的事件通知不能直接作为官方 Webhook 送达保证 |
| 微调、组织管理、计费、项目密钥等 | 排除在个人 Dot 网关首期承诺外。若确有业务需求，优先使用官方对应服务 |

### 10.4 可选官方后端的边界

建议保持默认关闭。启用时把路由绑定到独立的本机凭据或服务配置，限定允许的模型与端点。请求一旦发出，资源 ID、会话、文件、工具结果和后续检索都锁定原后端。未指定模型的资源请求按归属表路由，禁止拿一个后端的 ID 去另一个后端试探。

官方凭据仅由所配置的官方客户端使用，不能把窗桥、本地站点或 Dot 的令牌当官方密钥转发。原生路由保留上游状态、错误、事件顺序、用量与请求 ID，网关追踪号另存。禁用自动跨后端重试。若目标是官方接口和身份都完全一致，直接使用官方客户端连接官方端点更容易验证。

<a id="release"></a>
## 11. 交付顺序与验收

### 11.1 每个阶段交付什么

先完成 M0、M1，再让 M2 与 M3 共享会话账本。M4 依赖任务和事件记录。M5 的上游能力试验可以在 M1 后独立开展，不应阻塞前面几个版本。

| 里程碑 | 要合并的改动 | 放行条件 | 失败时如何回退 |
|---|---|---|---|
| M0 合同基线 | 固定官方规范与 SDK，复现第 1 节样例，修复字段和请求追踪 | 两种非流式、8 个 Responses 事件和 3 个 Chat 块全部通过样例校验，现有回归全绿 | 单独回退编码器，保留测试 |
| M1 统一入口和免审批 | 独立授权策略，消息归属账本，`--api` 入口，后台服务不依赖选中窗口 | 同一服务同时接两种协议，切页不再导致 A 收到 409。自动零审批，手动拒绝零派发 | 切回旧模式。确保未完成任务仍有原处理者 |
| M2 工具与 Agent | 客户端函数、两种回放、Chat 工具、多输出、首批附件组合 | Agents 默认回放完成测试函数闭环，不需要私有头。乱序多调用无串线 | 关闭新工具能力，已发调用仍可查询和正确结束 |
| M3 持久状态 | 按凭据隔离、检索、删除、Chat 资源、会话、分支与清理 | 保存态重启可读，无保存态不可检索，错凭据无数据，旧数据库能回退 | 迁移前备份，新增表只读保留，旧聊天库不做破坏性更新 |
| M4 并发与后台 | 多通道仲裁、事件日志、恢复、取消、SDK 默认重试测试 | 两条独立通道能重叠工作。每通道在途 ≤1，断线恢复无重复生成 | 暂停新任务，排空或核对在途记录，把并发上限收回 1 |
| M5 能力扩展 | Worker 分片、真实上游增量试验、可验证模型选择、Files、PDF | 每个能力分别有真实验证记录，未验证项不对外宣称可用 | 按能力撤回，保留旧 Worker 格式 |
| M6 可选扩展 | 官方路由、其他专用后端、WebSocket 和托管资源 | 用户显式选路，无意外跨后端传输，资源归属及费用策略通过测试 | 禁用新路由并保留已有资源的查询与清理入口 |

**建议第一批提交**

1. `tests/contract/` 加入规范摘要、代表性请求、事件回放、原版 SDK 检查。把现有缺失字段作为明确失败用例。
2. 统一 `responses_protocol.response/final_events` 与 `responses_sdk.chat_frames` 的子对象编码，补追踪头，确保当前基础模式和高级模式结果均符合约定。
3. 从 `workspace.py` 提取只负责决策的授权模块，保留 `--api-auto-approve`。用同一组离屏测试覆盖普通、兼容、Codex、固定试验、SDK、记忆和高级入口。
4. 引入 API 所有权表与按任务关联的回执分发器，移除对 `self.current` 的路由依赖。先保持单通道串行，等归属正确再扩并发。
5. 对标准函数实现完整历史回放，先让 `echo_test` 的第二轮在 Agents SDK 成功，再上多调用和文件。以现有高级模式作为兼容回退，不同时重写全部模块。

### 11.2 测试矩阵

| 编号 | 复验场景 | 成功标准 |
|---|---|---|
| A01 | 自动模式后台发送，切换侧栏、最小化、打开模态设置，进行工具续轮 | 100 轮测试中窗桥审批弹窗 0、错投 0。窗口交互不导致超时 |
| A02 | 手动模式各审批点选择拒绝，自动模式撤销通道或令牌 | 拒绝的步骤不执行，已完成的上一步只记录真实状态 |
| W01 | 官方 Python 和 Node 的普通创建、流助手、迭代器、Chat、模型详情 | 中文、表情、换行和 JSON 逐项一致。原生 SDK 无需自定义解析器 |
| W02 | Schema 工具与结构化答复，加入错误类型、拒答、异常结束 | 未验证结果不能标为成功，拒答不会被强行解析成业务对象 |
| T01 | Agents SDK 客户端函数，完整历史回放与父响应续轮各一次 | 不需要私有头，第一轮输出与第二轮结果对应，能获得最终文本 |
| T02 | 同名不同实参、乱序回传、缺项、重复调用 ID、错会话、下一轮仍带工具 | 合法调用正确配对，非法输入在派发前失败，未破坏原任务 |
| T03 | 当前 Codex CLI 的默认指令、短指令、`exec`、指定会话 `resume`、固定无副作用工具、异常断流 | 默认与短指令单独记录。必须真实通过工具回传，不能仅凭 CLI 退出码判定 |
| S01 | 保存、检索、列举输入、分页、更新、删除、重启、过期、跨凭据访问 | 数据归属无误，过期后不可取，`store:false` 不留下可检索正文 |
| S02 | 会话 A/B 隔离，父轮分支，不同 instructions，通道改绑 | 无串线和错误继承，不具备隔离能力的组合明确拒绝 |
| Q01 | 两条独立通道同时工作，同通道接收 10 条，桌面与 API 争用 | 不同通道可重叠，同一通道串行，排队有界，无饿死、遗失或错认回执 |
| Q02 | 对发送前、派发后、取件后、持久化后与 ack 前后分别注入断线、重启、重试 | 对有稳定键的请求测试 1,000 次，自动重复派发 0。无稳定键的边界单独记录 |
| B01 | 后台查询、取消与完成竞争、连续两次取消、中途按游标恢复 | 只产生一个真实终态，重连后无缺失、无重复终态、无第二次生成 |
| M01 | 旧站点和新站点，长度边界前后 1 字节，中文、多字节符号、转义字符和 3 张图片 | 按最终字节准确拒绝超限请求。超限不会静默截断、拆轮或发送 |
| M02 | 真实 Dot 回答长代码、图片问题、结构化内容、函数提议与返回 | 保存去敏的版本、能力、事件和结果。模拟通过不能替代真实通过 |
| R01 | 本地通道断开、模型不支持、官方后端未配置、错误资源归属 | 监测不到自动改投其他服务或携带错误凭据的请求 |

### 11.3 质量指标和发布说明

- **硬门槛**　现有离线回归持续全绿。已声明支持的标准样例全部通过固定规范和 SDK 行为检查。自动审批不弹窗，错会话交付、重复自动派发、静默改模型、静默转收费均为零。
- **性能目标，尚未实测**　在固定 Windows 测试机上，1 KiB 文本、模拟通道立即应答、预热后 1,000 请求，分开记录队列时间与网关耗时。建议非排队网关额外延迟 p95 ≤100 ms，后台接单 p95 ≤250 ms。当前 200 ms 定时取件需改为事件唤醒才能稳定接近目标。
- **线上时延**　分别记录 HTTP 首字节、SSE 首事件、首个非空正文、上游取件、上游完整回复、桌面取回和总耗时。至少报告样本数、p50、p95、失败率。缺少真实首片证据时只标注整答回传。
- **版本管理**　发布表按“客户端版本 × 路由 × 功能”记录未测、模拟通过、真实通过、受限、不可用。规范升级先生成路径、字段、默认值、枚举和必填项差异，经回归再更新锁定版本。不得仅凭演示对话宣布某个客户端全面兼容。
- **Codex 接入**　按[官方配置说明](https://developers.openai.com/codex/config-reference) 指定 Responses provider，在实际通过 WebSocket 验收前使用 HTTP/SSE。独立记录默认工具声明、上下文预算和重试策略，普通客户端接入不应要求替换全局 Codex 配置。
- **对照试验**　若后续用户已启用官方后端，用相同的去敏测试输入分别跑官方与窗桥。忽略 ID 值、时间戳和自然语言措辞，比较状态、字段类型与缺省值、事件顺序、工具关联、资源可见性、真实错误和重试副作用。单独记录模型质量，不能要求两次随机生成逐字相同。

<a id="fields"></a>
## 附录 A. 全字段处理表

按锁定规范递归展开 `$ref` 和 `allOf`，统计两个稳定创建请求的**顶层字段**。表内是目标处置策略，绝非声称所有字段已实现。包括固定版本留存的旧字段。字段存在不保证每个官方模型都允许它。当前 [SDK 解析器](../windowbridge/responses_sdk.py) 的 Responses 入口有 13 个顶层候选键，Chat 有 8 个，后续还有取值限制。

### A1. Responses · 35 个字段

| 字段 | 拟处理方式 |
|---|---|
| `model` | 按可用模型目录选路，响应标识与实际路由一致 |
| `input`、`instructions` | 有序保留多类型项、角色和本轮顶层指令。显式区分提示文本与模型的原生角色控制 |
| `previous_response_id`、`conversation` | 两种状态来源互斥。读取时验证主体、后端和存储有效性 |
| `store`、`metadata` | 本地资源生命周期。元数据按固定规范最多 16 对，键至多 64 字符，值至多 512 字符。不把元数据拼进提示词 |
| `stream`、`stream_options` | SSE 和可验证的流选项。Responses 的流选项不能套用 Chat 用量块 |
| `background`、`background_options` | 实现本地后台任务。没有相应处理能力时拒绝专用时窗和服务条件 |
| `tools`、`tool_choice`、`parallel_tool_calls` | 普通客户端函数按第 6 节。其他工具逐类准入，不忽略强制选择 |
| `max_tool_calls` | 仅对能实际控制的对应内置工具调用生效，不挪作客户端函数数量上限 |
| `text` | 输出格式、JSON、Schema 和详细程度分开。提示式详细程度只可作为明示近似 |
| `include` | 逐项判断能否返回真实内容，不能制造推理、搜索来源、日志或加密项 |
| `reasoning` | 后端可选的 effort 按模型映射。内部信息或推理摘要按真实支持情况返回 |
| `temperature`、`top_p`、`top_logprobs` | 需要实际采样及概率来源。Dot 无控制权时拒绝无法满足的值 |
| `max_output_tokens` | 需要原生输出预算控制，包含可能的推理开销。不得直接换算为字节截断 |
| `truncation`、`context_management` | 明确关闭时超限拒绝。自动截断和原生压缩仅在验证过相同行为时开放 |
| `prompt` | 需要可访问、版本明确的提示模板资源，不把模板 ID 当普通文字 |
| `prompt_cache_key`、`prompt_cache_options`、`prompt_cache_retention` | 缓存提示与真实缓存分开。无法履行保留要求时失败，不能报告虚构的缓存收益 |
| `service_tier`、`storage_routing` | 需要真实服务层级与存储路径。不能用本地优先级冒充官方保证 |
| `safety_identifier`、`user` | 区分调用方传入的数据标识和本机授权身份。旧字段按固定版本处理 |
| `access_programs`、`moderation` | 交由支持相应规则的真实后端处理。缺少相应能力时不作承诺 |
| `image` | 按固定规范的具体子字段验证，不能用输入图片支持推断所有图像选项可用 |

### A2. Chat Completions · 37 个字段

| 字段 | 拟处理方式 |
|---|---|
| `model`、`messages` | 保留角色、内容、工具结果和消息顺序。按 Chat 编码器生成 choices |
| `n` | 初期单候选。多候选须能独立计量、编号和结束，不复制同一答案 |
| `stream`、`stream_options` | Chat 数据块、用量请求和结束标记独立于 Responses |
| `store`、`metadata` | 通过 Chat 资源表保存与检索，按本地明确的保存配置处理 |
| `tools`、`tool_choice`、`parallel_tool_calls` | 支持嵌套函数声明、参数字符串、工具 ID 和多结果回传 |
| `functions`、`function_call` | 旧接口兼容层双向映射，冲突字段拒绝。不能只转入请求而忘记旧式返回 |
| `response_format` | text、json_object、json_schema 独立校验，保留 Chat 的包装形式 |
| `reasoning_effort`、`verbosity` | 分别映射实际模型能力和回答详细程度，不混用 |
| `max_completion_tokens`、`max_tokens` | 根据模型检查新旧参数支持，冲突值拒绝。不能承诺无法执行的上限 |
| `temperature`、`top_p`、`frequency_penalty`、`presence_penalty`、`logit_bias`、`seed` | 依赖解码器，不能只拼进提示词 |
| `logprobs`、`top_logprobs` | 由真实后端提供，不能从文本结果反推出概率 |
| `stop` | 只有原生停止或明确接受的本地可见文本截断才可用。后者不能声称减少上游推理开销 |
| `modalities`、`audio`、`prediction`、`web_search_options` | 需要相应的音频、预测或检索能力，未验证时逐字段拒绝 |
| `prompt_cache_key`、`prompt_cache_options`、`prompt_cache_retention` | 与 Responses 使用同一缓存能力表，保留各接口默认值 |
| `service_tier`、`moderation` | 需要真实后端服务能力 |
| `safety_identifier`、`user` | 按对应接口版本处理，不决定本机工具权限 |

**升级检查**　35 和 37 的分母来自这次固定的规范文件。每次更新要从两个创建请求重新提取顶层键，并另外检查嵌套联合类型、必填项、可空性、枚举、默认值、流式事件、错误与资源行为。不同协议中出现同名字段应分别测试。

<a id="reproduce"></a>
## 附录 B. 复验方法与依据

### B1. 运行现有离线测试

在 `dotwindow/` 根目录，用现有虚拟环境和带 `node:sqlite` 的 Node.js 运行。API 用例是第一条完整测试的子集。不会向真实 Dot 发送内容。

```powershell
$env:QT_QPA_PLATFORM = "offscreen"
.\.venv\Scripts\python.exe -B -m unittest discover -s tests
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -p "test_responses*.py"
node tests/site.mjs
```

### B2. 复现第 1.3 节的最小格式试验

将[固定版本 JSON 文件](https://raw.githubusercontent.com/openai/openai-openapi/a87fd4c77133a1d3142804403c8c277d9bfe85e4/openapi.json) 原样保存在仓库外。把以下 Python 代码另存为 `check_contract.py`，在 `dotwindow/` 根目录设置 `$env:PYTHONPATH = (Get-Location).Path`，用项目虚拟环境运行 `.\.venv\Scripts\python.exe -B check_contract.py 本地规范文件路径`。脚本仅读取规范和当前模块，无需 API Key，不连接任何通道。

```python
from hashlib import sha256
from pathlib import Path
import json
import sys
from jsonschema import Draft202012Validator
from windowbridge.responses_api import Call, completed
from windowbridge.responses_protocol import final_events, response
from windowbridge.responses_sdk import parse_sdk, chat_frames

raw = Path(sys.argv[1]).read_bytes()
expected = "86444d413be5a18dbd7e04c81cd476457c7230189f03fcc546a53328864bc8d7"
if sha256(raw).hexdigest() != expected:
    raise ValueError("Unexpected OpenAPI snapshot")
spec = json.loads(raw)

def valid(name, obj):
    schema = {
        "components": spec["components"],
        "$ref": "#/components/schemas/" + name,
    }
    return Draft202012Validator(schema).is_valid(obj)

req = parse_sdk({"model": "dot-window", "input": "hi"})
call = Call("hi", request=req)
for patch_sample in (False, True):
    final = completed(call, "OK中文")
    start = response(call, "in_progress")
    chat = chat_frames(call, final, False)[0]
    if patch_sample:
        for obj in (start, final):
            obj.update(access_programs=None, temperature=None, top_p=None)
        final["output"][0]["content"][0]["logprobs"] = []
        chat["choices"][0]["logprobs"] = None

    events = [("response.created", {"response": start}), *final_events(final)]
    passed = sum(
        valid("ResponseStreamEvent",
              {"type": name, "sequence_number": i, **payload})
        for i, (name, payload) in enumerate(events)
    )
    chunks = chat_frames(call, final, True)
    chat_ok = sum(valid("CreateChatCompletionStreamResponse", c) for c in chunks)
    print(patch_sample, valid("Response", final),
          valid("CreateChatCompletionResponse", chat),
          f"{passed}/{len(events)}", f"{chat_ok}/{len(chunks)}")
```

本轮基线输出如下。首列表示是否只修正内存样本，随后依次是两种非流式对象和两种流数据的校验结果。

```text
False False False 3/8 3/3
True True True 8/8 3/3
```

上线代码应由统一序列化器直接生成合规结果。届时**不修正样本的第一行**也应全部通过。该脚本只校验 JSON 数据对象，HTTP 头、SSE 分帧、SDK 重试、真实生成速度和多工具行为仍需第 11 节的测试。

### B3. 本机客户端验证方法

1. 以 `responses_api.start(0, ...)` 启动随机回环端口，生成测试令牌。分别开启高级与记忆模式。接收队列使用合成回执，生成普通中文、一个合法 JSON 对象或请求绑定的 `echo_test` 提议。
2. Python 与 Node 分别调用 `models.list/retrieve`、`responses.create/stream`、`chat.completions.create` 的普通及流式入口。记录最终文字、增量数量、错误码、是否有请求 ID。Python 另测两个 `parse` 助手。对每个不支持的字段单独加一项，避免由第一个错误掩盖其他结果。
3. Agents SDK 使用 `OpenAIResponsesModel`、`AsyncOpenAI`、`Runner.run`，关闭追踪，最多两轮。依次测试无工具、带一个函数但无私有头、带同一函数并加合法私有头。记录每次实际派发计数。函数仅返回固定测试值。
4. 自动批准试验复用 [离屏桌面测试装置](../tests/test_responses_proposal.py)，把实际接收器换成高级模式，内存数据库、模拟站点传输、不激活窗口。记录 `QMessageBox.exec` 次数、发送数、消息行数。最后从 A 切至 B 再请求 A。
5. 这些是本轮临时实验步骤。前述 B2 为可直接保存运行的脚本。其余新增实验应在 M0 固化为项目回归用例，真实 Dot 另作端到端验收。

### B4. 一手资料索引

| 查证内容 | 官方资料 |
|---|---|
| 路由、Schema、事件与字段 | [OpenAPI 固定提交](https://github.com/openai/openai-openapi/commit/a87fd4c77133a1d3142804403c8c277d9bfe85e4) · [Responses 创建](https://developers.openai.com/api/reference/resources/responses/methods/create) · [Chat API](https://developers.openai.com/api/reference/resources/chat) |
| 状态与存储 | [会话状态](https://developers.openai.com/api/docs/guides/conversation-state) · [数据控制](https://developers.openai.com/api/docs/guides/your-data) · [后台执行](https://developers.openai.com/api/docs/guides/background) |
| 事件与传输 | [流式响应](https://developers.openai.com/api/docs/guides/streaming-responses) · [WebSocket](https://developers.openai.com/api/docs/guides/websocket-mode) · [API 请求追踪](https://developers.openai.com/api/reference/overview/) |
| 工具与输出 | [函数调用](https://developers.openai.com/api/docs/guides/function-calling) · [内置工具](https://developers.openai.com/api/docs/guides/tools) · [MCP](https://developers.openai.com/api/docs/guides/tools-connectors-mcp) · [结构化输出](https://developers.openai.com/api/docs/guides/structured-outputs) |
| SDK 与客户端 | [Python](https://github.com/openai/openai-python) · [Node](https://github.com/openai/openai-node) · [Agents SDK](https://openai.github.io/openai-agents-python/models/) · [Codex 配置](https://developers.openai.com/codex/config-reference) |

动态指南会变化。复验时以固定提交、实测 SDK 版本和去敏样本为基线，把规范升级作为独立变更评审。
