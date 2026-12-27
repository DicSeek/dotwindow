# Codex 桌面端 × Dot 能力证据矩阵

**版本：M0–M6 离线与 L1 基线 + 2026-12-22 真实 A 通道 L2 实测（CLI/HTTP），桌面 UI 与 U 严格分栏登记**  
**对应方案：** [DOT-CODEX-DESKTOP-PARITY-PLAN.zh-CN.md](DOT-CODEX-DESKTOP-PARITY-PLAN.zh-CN.md)  
**客户端目标：** 未修改的 Codex 桌面端 / `codex-cli 0.179.0-alpha.5.1`（`exec` 与 `app-server`）  
**后端限制**　只连接已授权的 Dot 通道。此项实测使用 A 通道，未使用官方付费 API。

## 1. 证据规则

| 标记 | 含义 |
| --- | --- |
| L0 | 本地单元、协议、HTTP、状态或故障测试；可以包含合成客户端或合成模型 |
| L1 | 未修改的真实 Codex 客户端（`exec` / `app-server`）+ 当前生产网关 + 合成后端 |
| L2 | 未修改的真实 Codex 客户端 + 当前候选 + 真实 Dot |
| U | 可核验的上游原生事实；不能由本地事件、重放、估算或提示词代替 |

- `部分` 表示已实现的子集和限制明确存在，不表示全项通过。
- `模拟通过` 表示已有 L0 或 L1（未修改真实客户端 + 合成 Dot），但**尚未**取得当前候选在真实 Dot 上的 L2 签收。
- `未验证` 表示没有当前候选的对应证据；旧版本、CLI 或 SDK 的证据不能代替桌面端。
- `受限` 表示适配器可明确提供降级行为，但不能宣称原生等价。
- `阻塞` 表示需要上游或真实客户端能力/证据，不能用本地实现冒充。
- 每项结论都绑定客户端版本、候选源码摘要、Dot 通道和验证时间；这些条件变化时须重新验收。

## 2. 当前能力矩阵

| 能力 | 当前结论 | 已有证据（L0 / L1） | 尚缺证据 / 明确限制（L2 / U） |
| --- | --- | --- | --- |
| M0 客户端合同冻结 | 模拟通过，L0 + L1 | 已通过 `scripts/codex_contract_snapshot.py` 在隔离回环记录未修改 `codex-cli 0.179.0-alpha.5.1` 的 `exec` 与 `app-server` 脱敏合同并固化到 `tests/contract/codex_desktop_contract.json`（12 条工具声明：9 条可解析、3 条 `encrypted:true` 协作工具明确拒收；`wire_api="responses"`，未请求 WebSocket） | 客户端版本升级或桌面壳层参数变化时须重新冻结差异 |
| 显式 Dot 桌面配置与付费路由隔离 | 部分，L0 + L1 | `Profile` 固定 Dot 与 Codex 桌面客户端，独立支持 `child` 与 `project_v2` 传输；禁止官方访问对象、付费路由与混合旧配置 | 需当前候选安装包的真实桌面端 L2 复核 |
| 本机鉴权、回环监听与后台生命周期 | 部分，L0 | 既有 HTTP 回归 + `tests/test_desktop_m1.py` 覆盖本机鉴权、Host 校验、最小化/后台/模态窗口不误派发、换绑与代次变化失败闭合、跨会话与跨主体隔离 | 真实桌面 UI 多轮切页、换绑和重启仍需 L2 验收 |
| 三段容量边界（12 KB 问题） | 部分，L0 + L1 + 历史 L2 | 发送端按协商的 `apiTextVersion=1` 使用最高 720 KB，旧通道保持 12 KB。单轮预算受 `DOTWINDOW_API_DOT_MESSAGE_MAX` 限制。回执读取上限 320 KiB，单片最多 16 KiB，完整回包最多 256 KiB。详见 `windowbridge/api/capacity.py` 和 `tests/test_capacity.py`。 | 2026 年 12 月 22 日实测时，原站点尚未启用分片。使用前请独立核对已部署的 Worker。 |
| `PROJECT_V2` 核心开发闭环 | **L2 通过（CLI + 真实 A 通道）**，L0 + L1 + L2 | L0/L1：`scripts/codex_project_v2_probe.py`（6 请求、5 续接）。**L2（2026-12-22）**：未修改 `codex-cli 0.179.0-alpha.5.1` + `gpt-6.2-astra` `low` + 真实 A 通道通过 `scripts/codex_project_v2_live.py --live-a` 完整红—绿—构建闭环（证据 `dist/l2-evidence/l2-project-v2-core-loop-r2.json`）：7 次请求、6 次工具调用（`read marker.txt` → 红测 → `read measure.py` → `read test_measure.py` → `replace measure.py` → 绿测与构建 → 终答含真实 marker）、6 次子助手 `resume` 命中（节省 7,621 字节）；受保护文件未改、`git diff` 仅 `measure.py`、单测退出码 0、4/4 边界检查通过（`artifact_sha256` `1177486b526c05bfb201c5589c305da7c7f911f6865110f1faa831a7f854422f`），总耗时 296.29s | 当前 L2 为未修改 Codex CLI 隔离样例验收；未修改 Codex 桌面 GUI 交互式窗口下的真实 L2 闭环仍待单独复验 |
| 通用客户端工具闭环（含故障纠正与取消恢复） | 部分，L0 + L1 + L2（取消/工具往返） | L1：`scripts/codex_parity_probe.py --gateway --mode repair --inject-failure`（8 次请求含注入故障 exit 17 与纠错绿测）。**L2（2026-12-22）**：`scripts/codex_desktop_l2_suite.py --live-a` 通过 `function_continuation`（3 轮 `required`/`required`/`none` 精确召回双口令）、`function_continuation_pure`（T2 命中真实子助手 `resume`，节省 2,113 字节，T3 `tool_choice=none` 合同变更安全重建 `create` 并精确召回双口令）与 `cancel_and_recover`（`received` 后取消 ~2s 返回 HTTP 200 `status="cancelled"`，随后恢复回合正常返回 `RECOVERED_OK`） | 桌面 GUI 故障纠正闭环与通用 `dotwindow.agent.proposal.v3` 多步修复 L2 尚未执行 |
| 扩展工具声明字段与受保护协作工具边界 | 部分，L0 + L1 | `allowed_callers`、`async`、`defer_loading`、`output_schema` 均已解析保留；3 条含 `encrypted:true` 的 `collaboration.*` 工具继续失败闭合（`unsupported_protected_tool_schema`），绝不降级明文 | 动态受保护参数缺少上游加密协议，暂无法在 `code_mode` 下开放该 3 项协作工具 |
| 持久化续接、分支谱系与长任务（M3） | 模拟通过，L0 + L1 | `DesktopContinuations` 与 `ProjectContinuations` 均支持经 DPAPI `Ledger` 持久化（无明文正文/代码/结果）；`SessionLedger` 追踪 `parent_response_id` 与 `forked_from`；`tests/test_m3_long_tasks.py` 通过 10 个独立 20+ 轮长任务（211 个 HTTP 回合、第 10 轮中途重启网关、200/200 续接命中、分叉失效旧句柄、无重复执行） | 10 个独立长任务的真实 Dot L2 运行尚未执行 |
| 本地历史摘要与官方压缩边界（M3） | 受限，L0 | `windowbridge/api/history_summary.py` 实现明文适配器摘要 `dotwindow.local_summary.v1`：存在未决工具调用、未确认写入或待答用户问题时一律拒绝；通过随机事实、代码约束、工具结果与最新指令回忆测试；拒绝冒充官方 `compaction` 或 `reasoning.encrypted_content` | **官方原生压缩与加密推理仍为阻塞，U 缺失**；不得由本地摘要冒充 |
| 动态 MCP 与同名隔离（M4） | **部分，L0 + L1 + L2（双 stdio 同名隔离通过）** | L0：`tests/test_m4_mcp_subagents.py`。L1：`scripts/codex_m4_mcp_isolation_probe.py`。**L2（2026-12-22）**：未修改 `codex-cli 0.179.0-alpha.5.1` + 真实 A 通道（隔离预检已剥离 `<skills_instructions>`）通过 `mcp_dual_isolation`（两个独立 stdio MCP 服务 `alpha`/`beta` 暴露同名 `dotwindow_fixture`，并行执行且结果严格隔离，exit 0，2 轮分别 7,568 / 8,280 字节，证据 `dist/l2-evidence/l2-m2-m5-suite.json`） | 动态发现/撤销与桌面 GUI 交互审批的 L2 往返尚未签收；客户端本地 MCP 不得混称为 Dot 上游托管 MCP |
| 客户端子助手并行、发信、等待与中断（M4） | 部分，L0 | `tests/test_m4_mcp_subagents.py` 覆盖 `multi_agent_v1` 并行创建、发信、异步等待、关闭中断、`request_user_input_async` 与结果汇总，及未完成并行组拒收提前终结（409） | 需真实桌面端 + 真实 Dot L2 往返记录；`code_mode` 下带 `encrypted:true` 的 `collaboration.*` 仍保持明确拒绝 |
| 图片、PDF 与严格 JSON 组合（M5） | **部分，L0 + L2（图片/PDF+严格 JSON 通过）** | L0：`tests/test_m5_multimodal_capabilities.py`。**L2（2026-12-22）**：真实 A 通道通过 `image_strict_json`（`/v1/files` 上传 PNG + `stream=True` SSE + 严格 JSON 返回 `{"dominant":"green","verified":true}`，`X-DotWindow-Streaming: buffered`、`X-DotWindow-Usage: unavailable`、`X-DotWindow-Image-Detail: hint-only; normalized-jpeg`、`usage=None`；取件 25.98s，Dot 5.60s）与 `pdf_strict_json`（`pypdf` 提取真实 PDF 第 1 页随机口令、第 2 页诚实标 `no_extractable_text`，严格 JSON 精确返回；取件 9.09s，Dot 3.17s） | 真实 `pypdfium2` 渲染多页 PDF 视觉附件 L2 及桌面 GUI 附件组合验收待补；图片降采样与 PDF 文本提取不等价于上游原生视觉/文件能力 |
| 缓冲式 Responses SSE 与能力协商 | 受限，L0 + L1 + L2（实测时延分位） | 响应头固定标明 `X-DotWindow-Streaming: buffered` 与 `X-DotWindow-Usage: unavailable`；本地回环 50 样本 HTTP TTFB 中位 1.36 ms、SSE 首事件中位 1.44 ms。**L2 真实 A 通道实测（18 个完成回合，证据见 `dist/l2-evidence/`）**：`PROJECT_V2` 本机入队中位 703.0 ms（P95 848.2 ms）；唤醒取件 `pickup_ms` 中位 22,880.3 ms（P95 53,510.0 ms，范围 7.0–64.4s）；Dot 处理 `dot_processing_ms` 全量中位 15,159.8 ms（P95 20,641.0 ms），其中子助手 `WB_CHILD_V1`（13 样本）中位 16,101.1 ms（P95 20,641.0 ms），直连 `dot-window`（5 样本）中位 4,713.0 ms（P95 5,600.0 ms） | **上游逐 Token 实时流与精确 token 用量持续阻塞，U 缺失** |
| 稳定性故障注入、候选打包与回退演练（M6） | 部分，L0 | 180 例真实子进程强杀恢复（9 个故障阶段 × 20 轮，`os._exit(57)`）全通过，无重复写入、无租约串用；隔离构建脚本生成独立 `source.zip`、`windows-x64.zip`、`rollback-v4.zip` 并在干净临时解压目录分别复验离线 Qt 自检与回环冒烟，不接触现有 `portable-v4` 与 `8765` | 真实机器切换、真实 Dot 端到端稳定性与 L2 性能指标仍待联调补齐 |

## 3. 本轮明确没有取得的证据（诚实边界）

- 没有启动、停止或切换现有 `8765` / `3425` 服务，未修改用户正在使用的 Codex 客户端或旧启动器。
- 没有调用付费官方 API，也没有申请或读取官方 API Key。
- **尚未完成的 L2 / 部署项**：
  - 未修改 Codex 桌面 GUI 交互窗口（非 CLI）下的真实多轮、切页/最小化与重启复验尚未执行；
  - 10 个独立 20+ 轮真实 Dot 长任务尚未在 L2 执行；
  - 当时已经在本地构建包含分片回复及重复注册修复的 Worker，线上分片能力仍待验证。
  - 本次验证期间检测到 `dotwindow/windowbridge/api/` 存在其他并发进程写入（`extensions.py`、`usage_estimate.py`、`ws.py` 及更新的 `http.py`/`bridge.py`/`tools.py`），未触碰这些文件，也未在并发修改中强行重建发布包。
- **U 持续阻塞**：真实逐 Token 上游流、精确 token 用量、官方原生压缩及加密推理状态仍缺少上游依据，本地网关继续显式标为不可用。

## 4. 后续收口建议

1. 参照[升级说明](SETUP.md)在原站点发布 Worker 并检查版本，另行验证真实通道的分片回包。
2. 确认无其他并发进程修改 `dotwindow` 后，统一核对新增模块（`extensions.py`、`usage_estimate.py`、`ws.py`）、运行全量回归与 `scripts/release.py --check` 并按需重建候选安装包。
3. 如需继续补齐 L2 桌面 GUI 维度，在隔离测试工作区用未修改 Codex 桌面窗口复验切页/最小化/重启、10×20+ 长任务及 `pypdfium2` 视觉 PDF 页图组合。
